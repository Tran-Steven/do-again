import concurrent.futures
import errno
import hashlib
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from do_again.browser import runtime
from do_again.core import persistence, schema
from do_again.service import isolated_planner as planner


class JournalBytesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "journal.json"

    def test_unicode_key_order_and_platform_line_terminators(self):
        data = {"z": "é\n", "a": 1}
        planner._private_exclusive_json(self.path, data)
        self.assertEqual(self.path.read_bytes(), b'{"a": 1, "z": "\\u00e9\\n"}\n')
        with self.assertRaises(schema.OperatorError):
            planner._private_exclusive_json(self.path, {"other": 1})
        runtime._atomic_json(self.path, data)
        line = os.linesep.encode()
        browser = line.join([b'{', b'  "a": 1,', b'  "z": "\\u00e9\\n"', b'}', b''])
        self.assertEqual(self.path.read_bytes(), browser)
        schema.atomic_json(self.path, data)
        self.assertEqual(self.path.read_bytes(), browser.replace(b"\\u00e9", "é".encode()))
        self.assertEqual(schema.request_fingerprint(data), hashlib.sha256(
            '{"a":1,"z":"é\\n"}'.encode()).hexdigest())
        self.assertEqual(planner._receipt_digest(data), hashlib.sha256(
            b'{"a":1,"z":"\\u00e9\\n"}').hexdigest())

    def test_only_one_simultaneous_reservation_wins(self):
        def reserve(value):
            try:
                persistence.reserve_bytes(self.path, value)
                return value
            except FileExistsError:
                return None

        values = [bytes([i]) * 1024 for i in range(8)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            winners = [result for result in pool.map(reserve, values) if result]
        self.assertEqual(winners, [self.path.read_bytes()])
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_planning_identity_reproduces_legacy_projection(self):
        sources = [{"path": "é.py", "before_sha256": "old", "content": "ignored"}]
        key, digest = planner._planning_identity(Path("project"), "head", " goal ", sources, ["test"])
        prior = ('{"files":[{"before_sha256":"old","path":"é.py"}],"goal":"goal",'
                 '"head":"head","project":"project","test_command":["test"]}').encode()
        self.assertEqual(digest, hashlib.sha256(prior).hexdigest())
        self.assertEqual(key, "isolated-" + digest[:24])

    @unittest.skipUnless(hasattr(os, "O_DIRECTORY"), "directory fsync unavailable")
    def test_file_flush_precedes_publication_and_then_directory_flush(self):
        events = []
        fsync = os.fsync

        def trace(fd):
            events.append((stat.S_ISDIR(os.fstat(fd).st_mode), self.path.exists()))
            return fsync(fd)

        with patch.object(os, "fsync", side_effect=trace):
            persistence.replace_bytes(self.path, b"new")
        self.assertEqual(events, [(False, False), (True, True)])

    def test_full_disk_before_publish_and_interruption_after_link(self):
        self.path.write_bytes(b"old")
        with patch.object(os, "fsync", side_effect=OSError(errno.ENOSPC, "fixture")):
            with self.assertRaises(OSError):
                persistence.replace_bytes(self.path, b"lost")
        self.assertEqual(self.path.read_bytes(), b"old")
        self.path.unlink()
        with patch.object(persistence, "sync_directory", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                persistence.reserve_bytes(self.path, b"reserved")
        with self.assertRaises(FileExistsError):
            persistence.reserve_bytes(self.path, b"duplicate")
        self.assertEqual(self.path.read_bytes(), b"reserved")

    @unittest.skipIf(os.name == "nt", "symlink privileges vary")
    def test_no_symlink_destination_or_indirect_parent(self):
        sibling = self.path.with_name("sibling")
        sibling.write_bytes(b"retained")
        self.path.symlink_to(sibling)
        with self.assertRaises(OSError):
            persistence.replace_bytes(self.path, b"lost")
        self.path.unlink()
        self.path.symlink_to(self.path.parent, target_is_directory=True)
        with self.assertRaises(OSError):
            persistence.replace_bytes(self.path / sibling.name, b"lost")
        self.assertEqual(sibling.read_bytes(), b"retained")
