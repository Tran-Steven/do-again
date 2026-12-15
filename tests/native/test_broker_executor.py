from __future__ import annotations
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from do_again.core.agent import Agent
from do_again.core.broker_executor import BrokerExecutor
from do_again.core.schema import OperatorError, atomic_json, request_fingerprint, utc_now
from do_again.supervisor.macos_server import worktree_authority
from do_again.service import runtime


class BrokerExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name).resolve() / 'repo'
        self.repo.mkdir()
        self.policy = self.repo / 'policy.json'
        atomic_json(self.policy, {'allowed_operations': ['scratch_script','repo_script','run_tests','extended_exec','status','launchctl_action','self_update'],
                                 'repo_script_prefixes': ['tools/'], 'extended_exec_binaries': ['python3']})
        self.executor = BrokerExecutor(repo=self.repo, policy_path=self.policy, state_dir=self.repo / 'state')
        self.status = {'epoch':7, 'operator_intent':'active', 'production_ready':True, 'enforcement_verified':True,
                       'worktree':'/assigned/worktree', 'executables':[str(Path('/sealed/python3')),str(Path('/bin/bash'))],
                       'authority':{'repo_head':'a'*40,'repo_branch':'main'}}
        self.request = {'request_id':'request-0001','operation':'scratch_script','args':{'language':'python','content':'print(1)'},'expected':{'repo_head':'a'*40}}

    def test_policy_is_one_bounded_snapshot_even_for_status(self):
        from do_again.core import broker_executor

        with patch.object(broker_executor, "execution_policy", wraps=broker_executor.execution_policy) as read:
            agent = Agent(repo=self.repo, control_worktree=self.repo, branch="operator-control",
                          policy_path=self.policy, state_dir=self.repo / "state")
            read.assert_called_once()
            self.assertIs(agent.policy, agent.executor.policy)
        request = self.request | {"operation": "status", "args": {}}
        with patch.object(broker_executor.sys, "platform", "darwin"), patch.object(
                broker_executor, "broker_request", return_value=self.status) as broker:
            observed = agent.executor.execute(request)
        broker.assert_called_once_with(self.repo, {"operation": "status"})
        self.assertTrue(agent.result_succeeded(observed))
        for value in ({}, {"result": {}}, observed | {"authority_before": {}},
                      observed | {"result": self.status | {"production_ready": 1}}):
            self.assertFalse(agent.result_succeeded(value))
        for policy in ({"allowed_operations": "status"}, {"schema_version": True},
                       {"absolute_timeout_seconds": True}, {"repo_script_prefixes": [""]},
                       {"extended_exec_binaries": "python3"}, {"git_allowed_subcommands": ["status", 1]}):
            atomic_json(self.policy, policy)
            with self.subTest(policy=policy), self.assertRaises(OperatorError):
                broker_executor.execution_policy(self.policy)
        self.policy.write_bytes(b'{"allowed_operations":[],"allowed_operations":["status"]}')
        with self.assertRaises(OperatorError):
            broker_executor.execution_policy(self.policy)
        with self.policy.open("wb") as stream:
            stream.truncate(1_048_577)
        with self.assertRaisesRegex(OperatorError, "unreadable"):
            broker_executor.execution_policy(self.policy)

    def test_policy_alias_and_cross_project_executor_cannot_replace_admission(self):
        from do_again.core.broker_executor import execution_policy

        other = self.repo / "unrelated.json"
        atomic_json(other, {"allowed_operations": ["status"]})
        with self.assertRaisesRegex(OperatorError, "same project"):
            Agent(repo=self.repo, control_worktree=self.repo, branch="operator-control",
                  policy_path=other, state_dir=self.repo / "state", executor=self.executor)
        other.unlink()
        try:
            other.symlink_to(self.policy)
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaisesRegex(OperatorError, "unreadable"):
            execution_policy(other)

    def test_terminal_proof_binds_request_and_typed_outcome(self):
        from do_again.core.broker_executor import execution_state

        fingerprint = request_fingerprint(self.request)
        payload = dict(operation="scratch_script", request_fingerprint=fingerprint,
                       result=dict(returncode=0, timed_out=False))
        for delta, expected in (({}, "succeeded"), ({"returncode": 1}, "failed"),
                                ({"returncode": False}, "blocked_ambiguous_replay"),
                                ({"timed_out": True}, "blocked_ambiguous_replay"),
                                ({"state": "failed"}, "blocked_ambiguous_replay")):
            with self.subTest(delta=delta):
                proof = payload | {"result": payload["result"] | delta}
                self.assertEqual(execution_state(proof, self.request, fingerprint), expected)
        for delta in ({"operation": "repo_script"}, {"request_fingerprint": "b" * 64}, {"result": None},
                      {"result": {}}, {"result": {"state": "post_dispatch_uncertain"}}):
            self.assertEqual(execution_state(payload | delta, self.request, fingerprint), "blocked_ambiguous_replay")
        for op in ("git_commit", "git_publish", "dependency_install"):
            self.assertFalse(Agent.result_succeeded(dict(operation=op, result={"returncode": 0})))
            self.assertTrue(Agent.result_succeeded(dict(operation=op, result={"returncode": 0, "state": "succeeded"})))

    def test_old_policy_cannot_reenable_direct_host_operations(self):
        retired = ("read_file", "artifact_get", "artifact_put", "capture_screenshot", "full_process_list",
                   "process_signal", "launchctl_action", "self_update", "control_plane_launcher",
                   "deploy_cp1_bundle_at_stop")
        self.executor.policy["allowed_operations"].extend(retired)
        with patch("do_again.core.broker_executor.sys.platform", "darwin"), patch(
                "do_again.core.broker_executor.broker_request", return_value=self.status) as broker, patch(
                "subprocess.Popen") as spawn:
            for op in retired:
                with self.subTest(operation=op), self.assertRaises(OperatorError):
                    self.executor.execute(self.request | {"operation": op, "args": {}})
            self.assertTrue(all(call.args[1] == {"operation": "status"} for call in broker.call_args_list))
            spawn.assert_not_called()

    def test_script_and_interpreter_authority_remain_narrow(self):
        self.executor.policy["max_scratch_script_bytes"] = 8
        for language, program, extra in (("bash", "/bin/bash", ["do-again-scratch"]), ("python", "/sealed/python3", [])):
            request = self.request | {"args": dict(language=language, content="echo 123", argv=["x"])}
            packet = self.executor._packet(request, self.status)
            self.assertEqual(packet["argv"], [str(Path(program)), "-c", "echo 123", *extra, "x"])
            self.assertEqual(packet["request_fingerprint"], request_fingerprint(request))
            self.assertEqual(packet["expected_epoch"], self.status["epoch"])
        for change in ({"language": "ruby"}, {"content": ""}, {"content": "\x00"}, {"content": "é" * 5},
                       {"argv": ["ok", 1]}, {"argv": [None]}, {"path": "tools/task.py"}):
            with self.subTest(change=change), self.assertRaises(OperatorError):
                self.executor._packet(self.request | {"args": self.request["args"] | change}, self.status)
        for timeout in (True, 0, -1, 3601):
            with self.subTest(timeout=timeout), self.assertRaises(OperatorError):
                self.executor._packet(self.request | {"limits": {"timeout_seconds": timeout}}, self.status)
        for path in ("tools2/hidden.py", "tools/../other.py", "tools/build.exe"):
            with self.subTest(path=path), self.assertRaises(OperatorError):
                self.executor._packet(self.request | {"operation": "repo_script", "args": {"path": path}}, self.status)
        for args in ({"modules": ["-h"]}, {"modules": [""]}, {"discover": True, "modules": ["unused"]},
                     {"discover": 1, "modules": ["tests"]}, {"discover": True, "pattern": "../*.py"}):
            with self.subTest(args=args), self.assertRaises(OperatorError):
                self.executor._packet(self.request | {"operation": "run_tests", "args": args}, self.status)

    def test_extended_commands_require_policy_and_unique_registered_runner(self):
        self.executor.policy.update(extended_exec_binaries=["python3", "bash", "git", "find", "sed", "cat", "rm"],
                                    python_allowed_modules=["unittest", "py_compile", "other"],
                                    hard_denied_binaries=["rm"], git_allowed_subcommands=["status", "diff", "reset"])
        self.status["executables"].extend(str(Path("/sealed") / name) for name in ("git", "find", "sed", "cat", "rm"))
        def build(argv):
            return self.executor._packet(self.request | {"operation": "extended_exec", "args": {"argv": argv}}, self.status)
        for argv in (["git", "status"], ["python3", "-m", "unittest", "tests.case"],
                     ["python3", "-m", "py_compile", "tools/task.py"]):
            self.assertEqual(build(argv)["argv"], [str(Path("/sealed") / argv[0]), *argv[1:]])
        for argv in (["bash", "-c", "echo"], ["python3", "-c", "pass"], ["python3", "-m", "other"],
                     ["rm", "file"], ["git", "reset", "--hard"], ["git", "diff", "--output=file"],
                     ["git", "show"], ["find", ".", "-exec", "echo"], ["find", ".", "-delete"],
                     ["sed", "-i", "s/a/b/", "file"], ["cat", "../outside"], ["cat", "/outside"],
                     ["/elsewhere/python3", "-m", "unittest"]):
            with self.subTest(argv=argv), self.assertRaises(OperatorError):
                build(argv)
        self.status["executables"].append(str(Path("/other/git")))
        with self.assertRaises(OperatorError):
            build(["git", "status"])

    def test_positive_complete_test_evidence_is_required_for_both_python_routes(self):
        self.executor.policy["python_allowed_modules"] = ["unittest"]
        stream = "Ran 4 tests in 0.02s\n\nOK (skipped=1, expected failures=1)\n"
        complete = dict(returncode=0, timed_out=False, stdout="", stderr=stream, stdout_truncated=False,
                        stderr_truncated=False)
        variants = [complete | change for change in (
            {"returncode": False}, {"returncode": 1}, {"timed_out": True}, {"timed_out": 0},
            {"stdout_truncated": True}, {"stderr_truncated": True}, {"stderr": ""},
            {"stdout": "FAILED"}, {"stdout": "\ufffd"}, {"stderr": stream * 2},
            {"stderr": stream.replace("4 tests", "2 tests")}, {"stderr": "Ran 0 tests in 0.01s\nOK"},
            {"stderr": stream + "unclassified output"}, {"stdout": "x" * 1_048_576})]
        variants.append({k: v for k, v in complete.items() if k != "stderr_truncated"})
        with patch("do_again.core.broker_executor.sys.platform", "darwin"):
            for operation, args in (("run_tests", {"modules": ["tests.case"]}),
                                    ("extended_exec", {"argv": ["python3", "-m", "unittest", "tests.case"]})):
                request = self.request | {"operation": operation, "args": args}
                for i, result in enumerate([complete, *variants]):
                    with self.subTest(operation=operation, case=i), patch(
                            "do_again.core.broker_executor.broker_request", side_effect=[self.status, result, self.status]):
                        observed = self.executor.execute(request)
                        self.assertEqual(Agent.result_succeeded(observed), i == 0)
                        if i == 0:
                            report = observed["test_report"]
                            self.assertEqual((report["passed"], report["skipped"], report["expected_failures"]), (2, 1, 1))
                            self.assertEqual(report["output_bytes"], len(stream.encode()))
                            self.assertNotIn("elapsed_ms", report)
                        else:
                            self.assertIsNone(observed["test_report"])

    def test_lost_dispatch_or_lost_final_status_cannot_be_replayed(self):
        now = utc_now()
        result = {"returncode": 0, "timed_out": False}
        agent = Agent(repo=self.repo, control_worktree=self.repo, branch="operator-control",
                      policy_path=self.policy, state_dir=self.repo / "state")
        agent.acquire_remote_claim = Mock(return_value=True)
        agent.publish_receipt = Mock()
        agent.publish_status = Mock()
        cases = ([OperatorError("closed")], [self.status, OperatorError("lost")],
                 [self.status, result, OSError("lost")], [self.status, {"returncode": False}, self.status])
        for index, responses in enumerate(cases):
            rid = "dispatch-fixture-" + str(index)
            request = self.request | dict(request_id=rid, schema_version=1, issued_at_utc=now.isoformat(),
                                          expires_at_utc=(now + timedelta(minutes=5)).isoformat())
            path = agent.requests_dir / (rid + ".json")
            atomic_json(path, request)
            with self.subTest(case=index), patch("do_again.core.broker_executor.sys.platform", "darwin"), patch(
                    "do_again.core.broker_executor.broker_request", side_effect=responses) as broker:
                self.assertTrue(agent.process_path(path))
                receipt = agent.local_ledger(rid)["receipt"]
                self.assertEqual(receipt["state"], "blocked" if index == 0 else "blocked_ambiguous_replay")
                self.assertEqual(receipt["request_fingerprint"], request_fingerprint(request))
                if index == 2:
                    self.assertEqual(receipt["result"]["result"], result)
                agent.process_path(path)
                self.assertEqual(broker.call_count, len(responses))

    def test_git_commit_is_a_typed_capability_with_no_model_selected_branch(self):
        self.executor.policy['allowed_operations'].append('git_commit')
        request=self.request|{'operation':'git_commit','args':{'paths':['src/example.py'],'message':'fix example'}}
        with patch('do_again.core.broker_executor.sys.platform','darwin'), patch('do_again.core.broker_executor.broker_request',side_effect=[self.status,{'state':'succeeded','returncode':0},self.status]) as broker:
            self.executor.execute(request)
        packet=broker.call_args_list[1].args[1]
        self.assertEqual(packet['operation'],'git_commit')
        self.assertEqual(packet['expected_epoch'],7)
        self.assertEqual(packet['expected_head'],'a'*40)
        self.assertNotIn('branch',packet);self.assertNotIn('argv',packet)
        for extra in ({'branch':'main'},{'repo':'other'},{'argv':['git','push']},{'env':{}}):
            with self.assertRaises(OperatorError):self.executor._packet(request|{'args':request['args']|extra},self.status)

    def test_agent_defaults_to_broker_without_local_executor(self):
        agent = Agent(repo=self.repo, control_worktree=self.repo, branch='operator-control', policy_path=self.policy, state_dir=self.repo/'state')
        self.assertIsInstance(agent.executor, BrokerExecutor)

    def test_retired_host_executor_refuses_before_reading_policy_or_creating_state(self):
        from do_again.core.executor import LocalExecutor

        state = self.repo / "retired"
        with self.assertRaisesRegex(OperatorError, "retired"):
            LocalExecutor(repo=self.repo, policy_path=self.repo / "absent", state_dir=state)
        self.assertFalse(state.exists())

    def test_broker_preserves_identity_and_confines_interpreter(self):
        with patch('do_again.core.broker_executor.sys.platform','darwin'), patch('do_again.core.broker_executor.broker_request', side_effect=[self.status, {'returncode':0}, self.status]) as broker, patch('subprocess.Popen') as spawn:
            result = self.executor.execute(self.request)
        packet = broker.call_args_list[1].args[1]
        self.assertEqual(packet['argv'], [str(Path('/sealed/python3')),'-c','print(1)'])
        self.assertEqual(packet['cwd'], '.')
        self.assertEqual(packet['expected_head'], 'a'*40)
        self.assertEqual(packet['expected_authority'],self.request['expected'])
        self.assertEqual((result["epoch_before"], result["epoch_after"]), (7, 7))
        self.assertEqual(packet['request_fingerprint'],result['request_fingerprint'])
        spawn.assert_not_called()

    def test_pause_corrupt_or_incomplete_admission_never_dispatches(self):
        for change in ({'operator_intent':'paused'},{'operator_intent':'stopped'},{'operator_intent':'maintenance'}, {'production_ready':False}, {'enforcement_verified':False}, {'operator_intent':None}, {'fixture':False}, {'epoch':True}, {'epoch':None}):
            with self.subTest(change=change), patch('do_again.core.broker_executor.sys.platform','darwin'), patch('do_again.core.broker_executor.broker_request',return_value=self.status|change) as broker:
                with self.assertRaises(OperatorError):self.executor.execute(self.request)
                self.assertEqual(broker.call_count,1)

    def test_platform_and_broker_failure_have_no_fallback(self):
        with patch('do_again.core.broker_executor.sys.platform','win32'), patch('subprocess.Popen') as spawn:
            with self.assertRaises(OperatorError):self.executor.execute(self.request)
            spawn.assert_not_called()
        with patch('do_again.core.broker_executor.sys.platform','darwin'), patch('do_again.core.broker_executor.broker_request',side_effect=OperatorError('disconnected')), patch('subprocess.Popen') as spawn:
            with self.assertRaises(OperatorError):self.executor.execute(self.request)
            spawn.assert_not_called()

    def test_host_administration_and_unattested_fences_are_rejected(self):
        for change in ({'operation':'launchctl_action'}, {'operation':'self_update'}, {'expected':{'repo_dirty':False}}, {'expected':{'repo_head':'b'*40}}):
            with self.subTest(change=change), patch('do_again.core.broker_executor.sys.platform','darwin'), patch('do_again.core.broker_executor.broker_request',return_value=self.status) as broker:
                with self.assertRaises(OperatorError):self.executor.execute(self.request|change)
                self.assertEqual(broker.call_count,1)

    def test_path_escape_environment_and_unapproved_binary_are_rejected(self):
        for args in ({'language':'python','content':'print(1)','cwd':'../other'}, {'language':'python','content':'print(1)','cwd':'/other'}, {'language':'python','content':'print(1)','env':{'SSH_AUTH_SOCK':'secret'}}):
            with self.subTest(args=args):
                with self.assertRaises(OperatorError):self.executor._packet(self.request|{'args':args},self.status)
        with self.assertRaises(OperatorError):self.executor._packet(self.request|{'operation':'extended_exec','args':{'argv':['launchctl','kickstart']}},self.status)

    def test_tests_and_repository_scripts_use_assigned_worktree(self):
        packet=self.executor._packet(self.request|{'operation':'run_tests','args':{'discover':True}},self.status)
        self.assertEqual(packet['argv'][:4],[str(Path('/sealed/python3')),'-m','unittest','discover'])
        packet=self.executor._packet(self.request|{'operation':'repo_script','args':{'path':'tools/build.py','cwd':str(self.repo)}},self.status)
        self.assertEqual(packet['argv'],[str(Path('/sealed/python3')),str(Path('/assigned/worktree')/'tools/build.py')])
        self.assertEqual(packet['cwd'],'.')

    def test_foreground_rejects_before_preparation_or_service_probe(self):
        with patch('do_again.service.runtime.find_repo',return_value=self.repo), patch('do_again.service.runtime.reject_legacy_runtime',side_effect=OperatorError('paused')), patch('do_again.service.runtime.prepare_runtime') as prepare, patch('do_again.service.runtime.service_status') as status:
            with self.assertRaises(runtime.ServiceError):runtime.run_foreground(self.repo,once=True)
            prepare.assert_not_called();status.assert_not_called()

    def test_service_entrypoints_reject_before_any_launcher(self):
        for function in (runtime.install_service,runtime.restart_service, runtime._install_macos, runtime._restart_macos, runtime._install_linux, runtime._restart_linux, runtime._install_windows, runtime._restart_windows):
            with patch('do_again.service.runtime.find_repo',return_value=self.repo), patch('do_again.service.runtime.reject_legacy_runtime',side_effect=OperatorError('unregistered')), patch('do_again.service.runtime._require_supported_background_platform') as platform:
                with self.assertRaises(runtime.ServiceError):function(self.repo)
                platform.assert_not_called()
        with patch('do_again.service.runtime.reject_legacy_runtime',side_effect=OperatorError('paused')), patch('do_again.service.runtime.runtime_layout') as layout:
            with self.assertRaises(runtime.ServiceError):runtime.prepare_runtime(self.repo)
            layout.assert_not_called()

    def test_git_identity_does_not_execute_configuration(self):
        git=self.repo/'.git';git.mkdir();(git/'refs/heads').mkdir(parents=True)
        (git/'HEAD').write_text('ref: refs/heads/main\n');(git/'refs/heads/main').write_text('a'*40+'\n')
        with patch('subprocess.Popen') as spawn:
            self.assertEqual(worktree_authority(self.repo),{'repo_head':'a'*40,'repo_branch':'main'})
            spawn.assert_not_called()
        (git/'HEAD').write_text('ref: refs/heads/../../escape')
        with self.assertRaises(OperatorError):worktree_authority(self.repo)

    def test_daemon_rejects_before_agent_or_browser_creation(self):
        from do_again.service import daemon
        from argparse import Namespace
        args=Namespace(repo=str(self.repo))
        with patch.object(daemon,'parse_args',return_value=args), patch('do_again.supervisor.admission.require_active',side_effect=OperatorError('closed')), patch.object(daemon,'Agent') as agent, patch.object(daemon,'runtime_layout') as layout:
            with self.assertRaises(OperatorError):daemon.main([])
            args.reviewed_read_canary = ["fixture", "a" * 64]
            self.assertEqual(daemon.main([]), 2)
            agent.assert_not_called();layout.assert_not_called()

    def test_claim_rejects_before_control_branch_mutation(self):
        agent=Agent(repo=self.repo,control_worktree=self.repo,branch='operator-control',policy_path=self.policy,state_dir=self.repo/'state')
        with patch('do_again.supervisor.admission.require_active',side_effect=OperatorError('paused')), patch.object(agent,'sync') as sync, patch.object(agent,'publish_json') as publish:
            with self.assertRaises(OperatorError):agent.acquire_remote_claim(self.request)
            sync.assert_not_called();publish.assert_not_called()

    @unittest.skipUnless(__import__('os').name=='posix','native admission fence')
    def test_head_change_at_final_fence_prevents_spawn_and_started_marker(self):
        import threading
        from do_again.supervisor.macos_server import ProjectBroker
        from do_again.supervisor.macos_execution import ProjectExecution
        from do_again.supervisor.authority import AuthorityRegistry
        broker=object.__new__(ProjectBroker)
        broker.registry=AuthorityRegistry(self.repo/'authority.sqlite');broker.registry.initialize()
        epoch = broker.registry.set_intent(self.repo, 'active', goal_revision='accepted')
        broker.project=ProjectExecution(self.repo,401,401,'_doagain_da',self.repo/'work',(Path('/sealed/python3'),))
        broker.config={'operator_uid':501,'production_ready':True};broker.state=self.repo
        broker.lock=threading.Lock();broker.ledger=Mock();broker._verified=Mock(return_value=True)
        packet = self.executor._packet(self.request, self.status | {"epoch": epoch})

        def pause_and_resume(*args):
            broker.registry.set_intent(self.repo, "paused", goal_revision="accepted")
            broker.registry.set_intent(self.repo, "active", goal_revision="accepted")
            return {}

        with (patch("do_again.supervisor.macos_server.EXECUTION_ROOT", self.repo / "execution"),
              patch("do_again.supervisor.macos_server.os.chown"),
              patch("do_again.supervisor.macos_server.verify_installation"),
              patch("do_again.supervisor.macos_server.launch_spec", return_value={}) as spec,
              patch("do_again.supervisor.macos_server.worktree_authority", return_value={"repo_head": "b" * 40}) as authority,
              patch("subprocess.Popen") as spawn):
            for key in ("expected_head", "expected_authority", "expected_epoch", "request_fingerprint"):
                with self.subTest(key=key), self.assertRaises(OperatorError):
                    broker.dispatch({k: v for k, v in packet.items() if k != key}, 501)
            with self.assertRaisesRegex(OperatorError, "epoch"):
                broker.dispatch(packet | {"expected_epoch": True}, 501)
            spec.assert_not_called()
            with self.assertRaisesRegex(OperatorError, "worktree authority"):
                broker.dispatch(packet, 501)
            authority.return_value = self.status["authority"]
            spec.side_effect = pause_and_resume
            with self.assertRaisesRegex(OperatorError, "authority changed"):
                broker.dispatch(packet, 501)
            with self.assertRaisesRegex(OperatorError, "epoch"):
                broker.dispatch(packet, 501)
            self.assertEqual(spec.call_count, 2)
            spawn.assert_not_called()
            broker.ledger.reserve.assert_not_called()

    def test_packed_head_and_aliases(self):
        git=self.repo/'.git';git.mkdir();(git/'HEAD').write_text('ref: refs/heads/main\n')
        (git/'packed-refs').write_text('# packed\n'+'a'*40+' refs/heads/main\n')
        self.assertEqual(worktree_authority(self.repo)['repo_head'],'a'*40)
        (git/'HEAD').unlink()
        try:(git/'HEAD').symlink_to(git/'packed-refs')
        except OSError:self.skipTest('symlink unavailable')
        with self.assertRaises(OperatorError):worktree_authority(self.repo)

    def test_legacy_upgrade_defers_before_staging_when_admission_is_closed(self):
        from do_again.service import rollout
        stop, restart = Mock(), Mock()
        with (patch.object(rollout, "find_repo", return_value=self.repo),
              patch.object(rollout, "assess_upgrade", return_value={"blockers": []}),
              patch.object(runtime, "reject_legacy_runtime", side_effect=OperatorError("closed")) as gate):
            result = rollout.staged_upgrade(self.repo, apply=True, stop=stop, restart=restart)
        gate.assert_called_once_with(self.repo)
        self.assertFalse(result["applied"])
        self.assertTrue(result["deferred"])
        self.assertEqual(result["effective_blockers"][0]["kind"], "production_admission")
        stop.assert_not_called()
        restart.assert_not_called()
