from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from do_again.browser import runtime as browser


class BrowserLockTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = self.root / "delivery.lock"
        self.owner = self.lock / "owner.json"
        self.guard = self.root / ".delivery.lock.guard"

    def child(self, body, expected):
        source = Path(browser.__file__).resolve().parents[2]
        program = f"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, {str(source)!r})
from do_again.browser.runtime import _file_lock
from do_again.core.persistence import exclusive_guard
lock = Path({str(self.lock)!r})
guard = Path({str(self.guard)!r})
{body}
"""
        run = subprocess.run([sys.executable, "-IBS", "-c", program], cwd=self.root,
                             capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, expected, run.stderr)

    def test_guard_survives_reentry_and_recovers_after_abrupt_process_exit(self):
        with browser._file_lock(self.lock, timeout=0):
            owner = self.owner.read_bytes()
            with browser._file_lock(self.lock, timeout=0):
                self.assertEqual(self.owner.read_bytes(), owner)
            self.child("with exclusive_guard(guard, time.monotonic()) as ok: sys.exit(int(ok))", 0)
            self.assertEqual(self.owner.read_bytes(), owner)
        self.child("with _file_lock(lock, timeout=0): os._exit(17)", 17)
        self.assertTrue(self.owner.is_file())
        with browser._file_lock(self.lock, timeout=1):
            self.assertEqual(json.loads(self.owner.read_bytes())["pid"], os.getpid())
        self.assertEqual(self.guard.read_bytes(), b"")
        self.assertFalse(self.lock.exists())

    def test_dead_owner_cannot_bypass_timeout_on_denied_retirement(self):
        self.lock.mkdir()
        self.owner.write_text('{"pid":999999999}')
        with patch.object(Path, "rename", side_effect=PermissionError) as rename:
            with self.assertRaisesRegex(browser.BrowserError, "timed out"):
                with browser._file_lock(self.lock, timeout=0):
                    self.fail("entered a blocked lock")
            rename.assert_called_once()
        self.assertEqual(self.owner.read_text(), '{"pid":999999999}')

    def test_interrupted_owner_staging_is_preserved_on_recovery(self):
        self.lock.mkdir()
        partial = self.lock / ".owner.json.a1234_67"
        partial.write_bytes(b'{"pid":')
        os.utime(self.lock, (0, 0))
        with browser._file_lock(self.lock, timeout=1):
            self.assertTrue(self.owner.is_file())
        retired, = self.root.glob(".delivery.lock.*.retired")
        self.assertEqual((retired / partial.name).read_bytes(), b'{"pid":')

    def test_malformed_owner_or_unrecognized_content_is_never_discarded(self):
        self.lock.mkdir()
        for row in (b'{}', b'{"pid":true}', b'{"pid":99999999999999}', b' ' * 4100 + b'{"pid":1}'):
            self.owner.write_bytes(row)
            with self.assertRaisesRegex(browser.BrowserError, "invalid browser lock owner"):
                with browser._file_lock(self.lock, timeout=0):
                    self.fail("entered a malformed lock")
            self.assertEqual(self.owner.read_bytes(), row)
        self.owner.unlink()
        extra = self.lock / "evidence.json"
        extra.write_bytes(b"retain")
        os.utime(self.lock, (0, 0))
        with self.assertRaisesRegex(browser.BrowserError, "unexpected files"):
            with browser._file_lock(self.lock, timeout=0):
                self.fail("discarded unknown content")
        self.assertEqual(extra.read_bytes(), b"retain")

    def test_retirement_refuses_owner_change_even_inside_exception_handler(self):
        replacement = {"pid": os.getpid(), "token": "changed"}
        try:
            raise RuntimeError("surrounding handler")
        except RuntimeError:
            with self.assertRaisesRegex(browser.BrowserError, "could not release"):
                with browser._file_lock(self.lock):
                    self.owner.write_text(json.dumps(replacement))
                    with self.assertRaisesRegex(browser.BrowserError, "ownership changed"):
                        with browser._file_lock(self.lock):
                            self.fail("reentered another owner's lock")
        self.assertEqual(json.loads(self.owner.read_bytes()), replacement)

    def test_failed_release_preserves_submission_uncertainty(self):
        with self.assertRaises(browser.BrowserSubmissionUncertain) as caught:
            with browser._file_lock(self.lock):
                self.owner.write_text('{"pid":1,"token":"changed"}')
                raise browser.BrowserSubmissionUncertain("sent once")
        self.assertIn("preserve the browser lock", caught.exception.__notes__[0])
        self.assertTrue(self.owner.is_file())

    def test_owner_change_during_rename_preserves_retired_evidence(self):
        rename = Path.rename

        def substitute(path, target):
            self.owner.write_bytes(b'{"pid":1,"token":"other"}')
            return rename(path, target)

        with patch.object(Path, "rename", new=substitute):
            with self.assertRaisesRegex(browser.BrowserError, "could not release"):
                with browser._file_lock(self.lock):
                    pass
        retired, = self.root.glob(".delivery.lock.*.retired")
        self.assertEqual((retired / "owner.json").read_bytes(), b'{"pid":1,"token":"other"}')

    def test_cleanup_can_retry_after_removing_only_the_owner_record(self):
        remove = Path.rmdir
        attempts = []

        def retry_once(path):
            attempts.append(path)
            if len(attempts) == 1:
                raise PermissionError("temporary denial")
            return remove(path)

        with patch.object(Path, "rmdir", new=retry_once):
            with browser._file_lock(self.lock):
                pass
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertFalse(attempts[0].exists())

    def test_guard_cannot_overwrite_existing_data(self):
        self.guard.write_bytes(b"retain")
        with self.assertRaisesRegex(browser.BrowserError, "could not acquire"):
            with browser._file_lock(self.lock, timeout=0):
                self.fail("entered a nonempty guard")
        self.assertEqual(self.guard.read_bytes(), b"retain")
