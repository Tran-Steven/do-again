from __future__ import annotations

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

from do_again.core.schema import OperatorError, request_fingerprint
from do_again.supervisor import admission, macos_server as server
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
                            chat_assignment=self.grant)
        self.config = dict(operator_uid=501, source_sha="a"*40, production_ready=True,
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
        repo.mkdir()
        role = repo / "do-again.toml"
        route = repo / "do-again-chat-route.json"
        role.write_text("[do_again]\nbrowser = false\nembedded_chat = true\n")
        route.write_text(json.dumps(self.grant["route"]))
        def git(*args):
            return subprocess.check_output(["git", "-c", "user.email=dev@local.invalid", "-c", "user.name=test",
                                            *args], cwd=repo, timeout=10).decode().strip()
        git("init", "-q")
        git("add", ".")
        git("commit", "-qm", "test")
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
        for changes in (dict(github_repository="test/repo"), dict(uid=432, gid=432), dict(fixture=True)):
            with self.assertRaises(OperatorError):
                server.ProjectBroker(self.config, dict(self.project, **changes))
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
