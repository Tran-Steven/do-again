from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from canary_fixture import disconnected_broker, read_packet, read_request
from do_again.core import read_canary
from do_again.core.schema import OperatorError
from do_again.supervisor import read_canary as broker_read


class CanaryBrokerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.request = read_request("a"*40)
        self.packet = read_packet(self.request)
        self.broker = disconnected_broker(self, self.root, self.root / "repo", "a"*40)
        self.fixture = self.broker.project.worktree / read_canary.NAME

    def test_exact_bounded_read_reuses_the_supervisor_journal(self):
        with patch.object(broker_read, "_read", wraps=broker_read._read) as read:
            first = self.broker.dispatch(self.packet, 501)
            again = self.broker.dispatch(self.packet, 501)
        self.assertEqual(first, again)
        self.assertEqual(first["size_bytes"], 53)
        self.assertEqual(first["sha256"], "889bc74d28b2d00d8d206eb57aaf10ba40a9c5583e34227aad80509424baeb79")
        read.assert_called_once()
        self.assertEqual(self.broker.ledger.pending("fixture"), [])

    def test_unchanged_request_cannot_supply_executable_or_other_input(self):
        with self.assertRaises(OperatorError):
            self.broker.dispatch(self.packet | {"argv": ["ignored"]}, 501)
        for delta in ({"operation": "status"}, {"limits": {"timeout_seconds": 31}},
                      {"continuation": {}}, {"args": {"path": "$REPO/other"}},
                      {"expires_at_utc": self.request["issued_at_utc"]},
                      {"expected": self.request["expected"] | {"repo_dirty": 0}}):
            with self.subTest(delta=delta), self.assertRaises(OperatorError):
                self.broker.dispatch(read_packet(self.request | delta), 501)
        self.assertEqual(self.broker.ledger.pending("fixture"), [])

    def test_no_activation_or_authority_exception_for_canary(self):
        with self.assertRaises(OperatorError):
            self.broker.dispatch(self.packet, 502)
        for delta in ({"request_fingerprint": "f"*64}, {"expected_epoch": 7}, {"goal_revision": "other"}):
            with self.subTest(delta=delta), self.assertRaises(OperatorError):
                self.broker.dispatch(self.packet | delta, 501)
        for key, value in (("intent", "maintenance"), ("goal_revision", "")):
            with patch.dict(self.broker.registry.status.return_value, {key: value}), self.assertRaises(OperatorError):
                self.broker.dispatch(self.packet, 501)
        with patch.dict(self.broker.config, {"production_ready": False}), self.assertRaises(OperatorError):
            self.broker.dispatch(self.packet, 501)
        self.broker._verified.return_value = False
        with self.assertRaises(OperatorError):
            self.broker.dispatch(self.packet, 501)
        self.assertEqual(self.broker.ledger.pending("fixture"), [])

    def test_invalid_exact_length_is_never_returned_and_started_read_cannot_replay(self):
        self.fixture.write_bytes(b"?"*53)
        with self.assertRaisesRegex(OperatorError, "fixture bytes"):
            self.broker.dispatch(self.packet, 501)
        self.fixture.write_bytes(read_canary.DATA)
        with self.assertRaisesRegex(OperatorError, "ambiguous"):
            self.broker.dispatch(self.packet, 501)
        self.assertEqual(len(self.broker.ledger.pending("fixture")), 1)

    def test_file_aliases_and_extra_files_are_refused(self):
        import os
        alias = self.root / "another"
        os.link(self.fixture, alias)
        with self.assertRaises(OperatorError):
            broker_read._read(self.fixture.parent)
        alias.unlink()
        self.fixture.with_name("unrelated").write_text("test")
        with self.assertRaises(OperatorError):
            broker_read._read(self.fixture.parent)
