from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import tempfile
import time
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from do_again.core.control import git_environment
from do_again.core.schema import OperatorError, canonical_json, request_fingerprint
from do_again.supervisor import admission, macos_execution, macos_server as server
from do_again.supervisor.authority import AuthorityDenied, AuthorityRegistry, project_identity


class OperatorAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "authorized"
        self.registry = AuthorityRegistry(self.root / "supervisor" / "journal.sqlite")

    def test_missing_and_unregistered_authority_fail_closed(self):
        with self.assertRaises(AuthorityDenied):
            with self.registry.admit(self.repo, "spawn"):
                self.fail("effect admitted")
        self.assertFalse(self.registry.path.exists())
        self.registry.initialize()
        with self.assertRaises(AuthorityDenied):
            self.registry.status(self.repo)

    def test_intent_is_durable_and_other_projects_are_not_authorized(self):
        self.registry.initialize()
        self.registry.set_intent(self.repo, "active", goal_revision="accepted-plan-1")
        reopened = AuthorityRegistry(self.registry.path)
        with reopened.admit(self.repo, "claim") as grant:
            self.assertEqual(grant["epoch"], 1)
        with self.assertRaises(AuthorityDenied):
            with reopened.admit(self.root / "other", "claim"):
                self.fail("forged project admitted")
        for intent in ("paused", "maintenance", "stopped"):
            reopened.set_intent(self.repo, intent, goal_revision="accepted-plan-1")
            for action in ("install", "run", "claim", "spawn", "delivery", "rollover", "archive", "upgrade", "restart"):
                with self.assertRaises(AuthorityDenied):
                    with reopened.admit(self.repo, action):
                        self.fail("inactive project admitted")

    def test_pause_waits_for_effect_boundary_then_closes_admission(self):
        self.registry.initialize()
        self.registry.set_intent(self.repo, "active", goal_revision="plan")
        started, finished = threading.Event(), threading.Event()
        def pause():
            started.set()
            self.registry.set_intent(self.repo, "paused", goal_revision="plan")
            finished.set()
        with self.registry.admit(self.repo, "spawn"):
            thread = threading.Thread(target=pause)
            thread.start()
            self.assertTrue(started.wait(2))
            self.assertFalse(finished.wait(.1))
        thread.join(3)
        self.assertTrue(finished.is_set())
        with self.assertRaises(AuthorityDenied):
            with self.registry.admit(self.repo, "spawn"):
                self.fail("post-pause effect admitted")

    def test_corruption_and_unknown_schema_are_not_reinitialized(self):
        self.registry.path.parent.mkdir()
        self.registry.path.write_bytes(b"corrupt")
        with self.assertRaises(AuthorityDenied):
            self.registry.status(self.repo)
        self.assertEqual(self.registry.path.read_bytes(), b"corrupt")

    def test_symlink_authority_is_rejected(self):
        target = self.root / "target"
        target.write_bytes(b"sentinel")
        self.registry.path.parent.mkdir()
        self.registry.path.symlink_to(target)
        with self.assertRaises(AuthorityDenied):
            self.registry.initialize()
        self.assertEqual(target.read_bytes(), b"sentinel")

    def test_unknown_schema_fails_closed_and_is_preserved(self):
        import sqlite3
        self.registry.initialize()
        from contextlib import closing
        with closing(sqlite3.connect(self.registry.path)) as db, db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaises(AuthorityDenied):
            self.registry.status(self.repo)
        with self.assertRaises(AuthorityDenied):
            self.registry.initialize()

    def test_shared_permissions_and_hardlink_alias_are_rejected(self):
        import os
        self.registry.initialize()
        self.registry.path.chmod(0o644)
        if os.name == "posix":
            with self.assertRaises(AuthorityDenied):
                self.registry.status(self.repo)
        self.registry.path.chmod(0o600)
        os.link(self.registry.path, self.root / "alias")
        with self.assertRaises(AuthorityDenied):
            self.registry.status(self.repo)


def profile_checkout(repo, pin):
    repo.mkdir(parents=True)
    role, route = repo / "do-again.toml", repo / "do-again-chat-route.json"
    role.write_text("[do_again]\nbrowser = false\nembedded_chat = true\n")
    route.write_text(json.dumps(pin))
    env = dict(git_environment(), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file")

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.email=dev@local.invalid", "-c", "user.name=test",
                                        "-c", "core.hooksPath=/dev/null", *args], cwd=repo, env=env,
                                       timeout=10).decode().strip()

    git("init", "-q", "-b", "main")
    git("add", "--", role.name, route.name)
    git("commit", "-qm", "test")
    return git, role, route


class EmbeddedUpgradeComparisonTests(unittest.TestCase):
    def records(self, *, count=3, project="review", uid=431, epoch=2, home="/Users/example"):
        root = macos_execution.INSTALL_ROOT.as_posix()
        python = root + "/current/runtimes/python/bin/python3"

        def row(name, number):
            repo = home + "/" + name
            key = hashlib.sha256(repo.encode()).hexdigest()
            return dict(repo=repo, key=key, uid=number, gid=number, account=f"_doagain_t{number}",
                        worktree=(admission.EXECUTION_ROOT / key / "worktree").as_posix(), executables=[python],
                        goal_revision="synthetic", source_sha="b" * 40)

        parents = [row(f"old{i}", 410 + i) for i in range(count)]
        prior = dict(schema_version=1, source_sha="c" * 40, operator_uid=501, operator_gid=20,
                     operator_home=home, python=python, projects=parents, production_ready=False,
                     authority_path=root + "/state/supervisor.sqlite", dependency_artifacts={})
        manifest = dict(schema_version=1, source_sha=prior["source_sha"], files={"config.json": request_fingerprint(prior)})
        role = row(project, uid)
        grant = dict(version=1, project=role["key"], source_sha="a"*40, controller_sha256="2"*64, uid=uid,
                     goal_revision=role["goal_revision"], epoch=epoch, not_before=100, expires=200, limit=1,
                     conversation_sha256="4"*64, session_sha256="5"*64,
                     authority=dict(repo_head=role["source_sha"], repo_branch=None),
                     route=dict(surface="Chat", model="GPT-6.2", effort="High"))
        role["chat_assignment"] = grant
        preflight = dict(project=role["key"], proposal_sha256=request_fingerprint(grant),
                         profile={"do-again.toml": "1"*40, "do-again-chat-route.json": "2"*40},
                         native_admission="unchecked", active=False)
        statuses, assessments = {}, {}
        for old in parents:
            statuses[old["key"]] = dict(
                operator_intent="maintenance", production_ready=False, epoch=5, source_sha=prior["source_sha"],
                uid=old["uid"], worktree=old["worktree"], executables=[python], goal_revision=old["goal_revision"],
                authority=dict(repo_head=old["source_sha"], repo_branch=None), enforcement_blocker=None,
                controller_enabled=False, canary_authorized=False, unresolved_executions=[], inflight_request_ids=[],
                quarantined_publications=[], effect_journal=dict(schema_version=1, sha256="f"*64,
                                                                counts=dict(execution=3, capability_intent=1)))
            assessments[old["key"]] = dict(repo=old["repo"], safe=True, blockers=[], pending_requests=[],
                                            outbox_pending=[], started_requests=[],
                                            service=dict(repo=old["repo"], running=False, stopped=True, pid=None))
        return dict(config_bytes=canonical_json(prior), manifest_bytes=canonical_json(manifest),
                    manifest_sha256=request_fingerprint(manifest), preflight=preflight, statuses=statuses,
                    assessments=assessments, proposed=dict(prior, projects=[*parents, role], source_sha=grant["source_sha"]))

    def test_supplied_metadata_is_never_host_or_activation_evidence(self):
        records = self.records()
        before = repr(records)
        with patch.object(Path, "resolve", side_effect=AssertionError), patch("sqlite3.connect", side_effect=AssertionError), \
                patch.object(admission, "broker_request", side_effect=AssertionError):
            result = admission.compare_embedded_upgrade(**records)
        self.assertEqual(repr(records), before)
        self.assertEqual((result["installable"], result["active"], result["native_admission"]), (False, False, "unchecked"))
        self.assertEqual((result["host_inventory"], result["registration_epoch"]), ("unverified", "unverified"))
        next(iter(records["statuses"].values()))["epoch"] += 1
        self.assertNotEqual(admission.compare_embedded_upgrade(**records), result)

    def test_changed_parent_or_grant_and_colliding_identity_are_rejected(self):
        for changes in (dict(count=2), dict(uid=410), dict(epoch=1), dict(project="OLD1/subtree"),
                        dict(project=".do-again-read-fixture/other")):
            with self.subTest(changes=changes), self.assertRaises(OperatorError):
                admission.compare_embedded_upgrade(**self.records(**changes))
        for change in ("pin", "config", "policy", "old", "new", "enable", "remove"):
            records = self.records()
            proposal = records["proposed"]
            rows = proposal["projects"]
            if change == "pin":
                records["manifest_sha256"] = "0"*64
            elif change == "config":
                records["config_bytes"] += b" "
            elif change == "policy":
                records["preflight"]["proposal_sha256"] = "0"*64
            elif change == "old":
                rows[1]["executables"].append("/bin/sh")
            elif change == "new":
                rows[-1]["github_repository"] = "example/repo"
            elif change == "enable":
                proposal["production_ready"] = True
            else:
                rows.pop(1)
            with self.subTest(change=change), self.assertRaises(OperatorError):
                admission.compare_embedded_upgrade(**records)

    def test_an_orphaned_planning_grant_cannot_be_inherited_by_a_delivery_assignment(self):
        for field in ("controller_goal", "controller_profile", "reviewed_task_scope",
                      "hosted_planning_scope", "browser_planning_scope"):
            records = self.records()
            previous = json.loads(records["config_bytes"])
            previous[field] = records["proposed"][field] = {}
            manifest = json.loads(records["manifest_bytes"])
            manifest["files"]["config.json"] = request_fingerprint(previous)
            records.update(config_bytes=canonical_json(previous), manifest_bytes=canonical_json(manifest),
                           manifest_sha256=request_fingerprint(manifest))
            with self.subTest(field=field), self.assertRaisesRegex(OperatorError, "conflicting permissions"):
                admission.compare_embedded_upgrade(**records)

    def test_external_obligations_or_missing_proof_hold_the_comparison(self):
        for name, fields in (("statuses", {"inflight_request_ids": ["old"], "unresolved_executions": [{}],
                                           "quarantined_publications": [{}], "effect_journal": {},
                                           "operator_intent": "paused", "epoch": True}),
                             ("assessments", {"started_requests": ["old"], "outbox_pending": ["held"],
                                              "blockers": [{}], "service": {"repo": "/Users/example/old0", "running": True}})):
            for field, value in fields.items():
                records = self.records()
                next(iter(records[name].values()))[field] = value
                with self.subTest(field=field), self.assertRaises(OperatorError):
                    admission.compare_embedded_upgrade(**records)

    @unittest.skipUnless(os.name == "posix", "requires local advisory locks")
    def test_disposable_maintenance_and_separate_grant_never_contact_chat(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = root / "operator"
        for module in (admission, macos_execution, server):
            self.enterContext(patch.object(module, "EXECUTION_ROOT", root / "assigned"))
        for module in (macos_execution, server):
            self.enterContext(patch.object(module, "INSTALL_ROOT", root / "maintenance"))
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.enterContext(patch.dict(os.environ, DO_AGAIN_HOME=str(home / ".do_again")))
        self.enterContext(patch.object(server, "AuthorityRegistry", side_effect=lambda path, owner_uid: AuthorityRegistry(path)))
        self.enterContext(patch.object(server, "machine_identity", side_effect=lambda config: {
            "synthetic": True, "manifest_sha256": request_fingerprint(config)}))
        records = self.records(home=str(home))
        proposal = records["proposed"]
        role = proposal["projects"][-1]
        grant = role["chat_assignment"]
        repo, assigned = Path(role["repo"]), Path(role["worktree"])
        git, _, _ = profile_checkout(repo, grant["route"])
        role["source_sha"] = head = git("rev-parse", "HEAD")
        assigned.parent.mkdir(parents=True)
        git("clone", "-q", "--no-hardlinks", str(repo), str(assigned))
        git("-C", str(assigned), "checkout", "-q", "--detach", head)
        grant["authority"] = server.worktree_authority(assigned)
        records["preflight"] = admission.preflight_embedded(repo, grant, current=head)
        self.assertFalse(admission.compare_embedded_upgrade(**records)["installable"])

        def registered(config, row):
            registry = AuthorityRegistry(Path(config["authority_path"]))
            registry.initialize()
            self.assertEqual(registry.set_intent(repo, "maintenance", goal_revision=row["goal_revision"]), 1)
            return server.ProjectBroker(config, row)

        def status(broker):
            return broker.dispatch({"operation": "status"}, 501)

        peer = Mock()
        packet = dict(operation="reserve_chat", assignment=request_fingerprint(grant), turn="7"*64, evidence="8"*64)
        held = registered(proposal, role)
        original = status(held)
        self.assertEqual((original["operator_intent"], original["epoch"], original["chat_remaining"]), ("maintenance", 1, 1))
        with self.assertRaises(OperatorError):
            held.operator_intent("active")
        with self.assertRaises(OperatorError):
            held.chat_permit(packet, 501, peer)

        isolated = root / "independent-simulation"
        self.enterContext(patch.object(server, "INSTALL_ROOT", isolated))
        now = int(time.time())
        fresh = dict(grant, not_before=now-1, expires=now+300, session_sha256="9"*64)
        selected = dict(role, chat_assignment=fresh)
        simulation = dict(proposal, projects=[selected], production_ready=True, authority_path=str(isolated / "test.sqlite"))
        broker = registered(simulation, selected)
        proof = broker.state / "enforcement.json"

        def evidence(config):
            proof.write_bytes(canonical_json(dict(identity=server.machine_identity(config), result={"verified": True})))

        evidence(proposal)
        with self.assertRaises(OperatorError):
            broker.operator_intent("active")
        evidence(simulation)
        self.assertEqual(broker.operator_intent("active")["epoch"], 2)
        with self.assertRaises(OperatorError):
            broker.chat_permit(packet, 501, peer)
        packet["assignment"] = request_fingerprint(fresh)
        evidence(proposal)
        with self.assertRaises(OperatorError):
            broker.chat_permit(packet, 501, peer)
        evidence(simulation)
        git("-C", str(assigned), "commit", "--allow-empty", "-qm", "drift")
        with self.assertRaises(OperatorError):
            broker.chat_permit(packet, 501, peer)
        git("-C", str(assigned), "checkout", "-q", "--detach", head)
        peer.sendall.assert_not_called()
        self.assertEqual(status(broker)["chat_remaining"], 1)
        with patch.object(admission, "sys") as platform, patch.object(
                admission, "broker_request", side_effect=lambda project, packet, timeout: broker.dispatch(packet, 501)):
            platform.platform = "darwin"
            expected = fresh["route"], fresh["goal_revision"], 2, packet["assignment"]
            self.assertEqual(admission.require_embedded(repo, fresh, current=head), expected)
            with self.assertRaises(OperatorError):
                admission.require_embedded(repo, dict(fresh, controller_sha256="7"*64), current=head)
        broker.chat_permit(packet, 501, peer)
        peer.sendall.assert_called_once()
        self.assertEqual(status(broker)["chat_remaining"], 0)
        self.assertEqual(status(held), original)


@unittest.skipUnless(os.name == "posix", "requires local advisory locks")
class EmbeddedAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = self.root / "project"
        key = project_identity(repo)
        self.registry = AuthorityRegistry(self.root / "authority.sqlite")
        self.registry.initialize()
        self.registry.set_intent(repo, "maintenance", goal_revision="accepted")
        now = int(time.time())
        self.grant = dict(version=1, project=key, source_sha="a"*40, uid=431, controller_sha256="2"*64,
                          goal_revision="accepted", epoch=2, not_before=now-30, expires=now+600, limit=2, session_sha256="3"*64,
                          route=dict(surface="Chat", model="GPT-6.2", effort="High"), conversation_sha256="9"*64,
                          authority=dict(repo_head="b"*40, repo_branch=None))
        self.project = dict(repo=str(repo), key=key, uid=431, gid=431, account="_doagain_tt",
                            worktree=str(server.EXECUTION_ROOT / key / "worktree"), executables=["/bin/false"],
                            source_sha=self.grant["authority"]["repo_head"], goal_revision=self.grant["goal_revision"],
                            chat_assignment=self.grant)
        self.config = dict(operator_uid=501, source_sha="a"*40, production_ready=True, python="/bin/false",
                           authority_path=str(self.registry.path), projects=[self.project])
        self.enterContext(patch.object(server, "AuthorityRegistry", return_value=self.registry))
        self.enterContext(patch.object(server, "INSTALL_ROOT", self.root))
        self.enterContext(patch.object(server, "worktree_authority", return_value=dict(self.grant["authority"])))
        self.enterContext(patch.object(server.ProjectBroker, "_verified", return_value=True))
        self.broker = server.ProjectBroker(self.config, self.project)
        self.packet = dict(operation="reserve_chat", assignment=request_fingerprint(self.grant),
                           turn="4"*64, evidence="5"*64)

    def test_operator_and_project_packets_cannot_change_socket_roles(self):
        operators = {self.project["key"]: self.broker}
        pause = dict(operation="set_intent", project=self.project["key"], intent="paused")
        with self.assertRaises(OperatorError):
            self.broker.dispatch(pause, 501)
        with self.assertRaises(OperatorError):
            server._operator_action(operators, self.packet)
        self.assertEqual(server._operator_action(operators, pause)["intent"], "paused")
        with self.assertRaises(OperatorError):
            server._serve(self.config, self.root / "unused", broker=self.broker, operators=operators)

    def test_connections_share_one_deadline_and_reject_multiple_responses(self):
        from do_again.supervisor import macos_client, macos_execution
        connection = Mock()
        connection.recv.side_effect = [b'{"ok":', b'true}\n']
        with patch.object(macos_execution.time, "monotonic", side_effect=[1, 3, 4, 5]), self.assertRaises(OperatorError):
            server.receive_packet(connection, deadline=5)
        self.assertEqual([call.args[0] for call in connection.settimeout.call_args_list], [4, 1])
        for data in (b'{"ok":true,"result":{}}\n{}\n', b'{"ok":true,"result":{},"other":1}\n',
                     b'{"ok":true,"ok":false,"result":{}}\n'):
            left, right = socket.socketpair()
            with left, right, patch.object(macos_client.socket, "socket") as opened, patch.object(
                    macos_client, "peer_uid", return_value=0):
                transport = opened.return_value.__enter__.return_value
                transport.recv = left.recv
                right.sendall(data)
                with self.assertRaises(OperatorError):
                    macos_client._request(self.root / "unused.sock", {"operation": "status"}, timeout=1)

    def test_delivery_role_blocks_worker_probe_before_touching_maintenance_evidence(self):
        self.config["production_ready"] = False
        previous = self.registry.status(self.broker.project.repo)
        self.assertEqual(previous["intent"], "maintenance")
        records = [self.broker.state / name for name in ("enforcement.json", "enforcement-blocker.json")]
        for path in records:
            path.write_bytes(path.name.encode())
        with patch.object(server, "verify_installation", side_effect=AssertionError) as verify, patch(
                "do_again.supervisor.macos_probe.verify_dedicated_boundary", side_effect=AssertionError) as probe:
            with self.assertRaisesRegex(OperatorError, "embedded delivery"):
                self.broker.dispatch({"operation": "probe"}, 501)
        verify.assert_not_called()
        probe.assert_not_called()
        self.assertEqual(self.registry.status(self.broker.project.repo), previous)
        for path in records:
            self.assertEqual(path.read_bytes(), path.name.encode())

    def test_delivery_role_never_grants_an_executor_or_publication_credential(self):
        self.broker.operator_intent("active")
        for operation in ("execute", "git_commit", "canary_read", "git_publish", "dependency_install"):
            with self.assertRaises(OperatorError):
                self.broker.dispatch(dict(operation=operation), 501)
        with self.assertRaises(OperatorError):
            self.broker.operator_github_token("unused")
        status = self.broker.dispatch(dict(operation="status"), 501)
        with patch.object(admission, "broker_request", return_value=status), patch.object(
                admission, "sys") as system:
            system.platform = "darwin"
            with self.assertRaises(OperatorError):
                admission.require_active(self.broker.project.repo)
        for fields in (dict(operator_intent="paused"), dict(source_sha="b"*40), dict(uid=430), dict(epoch=1),
                       dict(goal_revision="other"), dict(authority=dict(repo_head="a"*40, repo_branch=None)),
                       dict(worktree="/tmp"), dict(production_ready=False), dict(fixture=True),
                       dict(enforcement_verified=False), dict(unresolved_executions=[{}])):
            with self.assertRaises(OperatorError):
                admission.check_assignment(self.grant, self.project["key"], dict(status, **fields))

    def test_policy_preflight_is_inactive_and_requires_both_exact_committed_inputs(self):
        repo = self.broker.project.repo
        git, role, route = profile_checkout(repo, self.grant["route"])
        grant = dict(self.grant, authority=dict(repo_head=git("rev-parse", "HEAD"), repo_branch=None))
        home = self.root / "home"
        with patch.object(Path, "home", return_value=home), patch.dict(
                os.environ, DO_AGAIN_HOME=str(home / ".do_again")), patch.object(
                admission, "broker_request", side_effect=AssertionError("contacted broker")):
            row = admission.preflight_embedded(repo, grant)
            self.assertFalse(row["active"])
            self.assertEqual(row["native_admission"], "unchecked")
            self.assertEqual(row["proposal_sha256"], request_fingerprint(grant))
            for path in (role, route):
                original = path.read_bytes()
                path.write_bytes(original+b"\n")
                with self.assertRaises(OperatorError):
                    admission.preflight_embedded(repo, grant)
                path.write_bytes(original)
            git("rm", "-q", role.name)
            git("commit", "-qm", "remove")
            role.write_text("[do_again]\nbrowser = false\nembedded_chat = true\n")
            with self.assertRaises(OperatorError):
                admission.preflight_embedded(repo, grant)
            revoked = git("rev-parse", "HEAD")
            git("add", role.name)
            git("commit", "-qm", "restore role in local checkout")
            self.assertEqual(admission.preflight_embedded(repo, grant, current=git("rev-parse", "HEAD")), row)
            for head in (revoked, "HEAD"):
                with self.assertRaises(OperatorError):
                    admission.preflight_embedded(repo, grant, current=head)
            self.assertFalse(home.exists())

    def test_embedded_and_general_permissions_cannot_share_a_registration(self):
        for changes in (dict(github_repository="test/repo"), dict(uid=432, gid=432), dict(fixture=True),
                        dict(source_sha="7"*40), dict(goal_revision="old"), dict(executables=["/bin/false", "/bin/sh"])):
            row = dict(self.project, **changes)
            with self.subTest(changes=changes), self.assertRaises(OperatorError):
                server.ProjectBroker(dict(self.config, projects=[row]), row)
        for rows in ([], [self.project, self.project], [dict(self.project, account="_doagain_new")]):
            with self.assertRaises(OperatorError):
                server.ProjectBroker(dict(self.config, projects=rows), self.project)
        left, right = socket.socketpair()
        with left, right:
            right.sendall(b'{"operation":"status","operation":"reserve_chat"}\n')
            with self.assertRaises(OperatorError):
                server.receive_packet(left)

    def test_old_assignment_cannot_be_reactivated_after_pause(self):
        self.broker.operator_intent("active")
        self.broker.operator_intent("paused")
        with self.assertRaises(OperatorError):
            self.broker.operator_intent("active")

    def test_duplicate_lost_response_and_budget_survive_restart(self):
        self.broker.operator_intent("active")
        left, right = socket.socketpair()
        with left, right:
            right.close()
            with self.assertRaises(OSError):
                self.broker.chat_permit(self.packet, 501, left)
        self.broker = server.ProjectBroker(self.config, self.project)
        self.assertEqual(self.broker.dispatch(dict(operation="status"), 501)["chat_remaining"], 1)
        for fields in ({}, dict(evidence="7"*64), dict(turn="7"*64, extra=True)):
            with self.assertRaises(OperatorError):
                self.broker.chat_permit(dict(self.packet, **fields), 501, None)
        left, right = socket.socketpair()
        with left, right:
            right.shutdown(socket.SHUT_WR)
            self.broker.chat_permit(dict(self.packet, turn="7"*64), 501, left)
        with self.assertRaises(OperatorError):
            self.broker.chat_permit(dict(self.packet, turn="8"*64), 501, None)
        status = self.broker.dispatch(dict(operation="status"), 501)
        self.assertEqual(status["chat_remaining"], 0)
        admission.check_assignment(self.grant, self.project["key"], status)
        with patch.object(admission, "broker_request", return_value=status), self.assertRaises(OperatorError):
            admission.DeliveryFence(self.broker.project.repo, self.packet["assignment"]).check_capacity()

    def test_pause_serializes_with_the_short_lived_delivery_connection(self):
        self.broker.operator_intent("active")
        left, right = socket.socketpair()
        done = threading.Event()
        def pause():
            self.broker.operator_intent("paused")
            done.set()
        with left, right:
            right.settimeout(3)
            worker = threading.Thread(target=self.broker.chat_permit, args=(self.packet, 501, left))
            worker.start()
            reply = json.loads(right.recv(4096))
            self.assertEqual(reply["result"], {"permit":request_fingerprint(self.packet), "expires":self.grant["expires"]})
            closer = threading.Thread(target=pause)
            closer.start()
            self.assertFalse(done.wait(.1))
            right.shutdown(socket.SHUT_WR)
            worker.join(3)
            closer.join(3)
        self.assertTrue(done.is_set())
        with self.assertRaises(OperatorError):
            self.broker.chat_permit(dict(self.packet, turn="f"*64), 501, None)
