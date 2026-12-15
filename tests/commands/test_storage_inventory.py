from __future__ import annotations

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "storage_inventory.py"
SPEC = importlib.util.spec_from_file_location("storage_inventory", SCRIPT)
assert SPEC and SPEC.loader
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)


class StorageInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.root = self.home / ".do_again"
        self.root.mkdir()

    def write(self, relative, content=b"data", *, age_days=None):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        if age_days is not None:
            old = time.time() - age_days * 86400
            os.utime(path, (old, old))
            os.utime(path.parent, (old, old))
        return path

    def test_reports_storage_without_changing_files(self):
        old = self.write("src/__pycache__/module.pyc", b"a" * 700, age_days=50)
        recent = self.write("tests/.pytest_cache/recent", b"b" * 500)
        protected = self.write("state/receipts/receipt.json", b"c" * 300)
        root = module.inventory([self.root], now=time.time(), relative_paths=True)
        entry = root["roots"][0]
        self.assertEqual(entry["apparent_bytes"], 1500)
        self.assertEqual(entry["files"], 3)
        self.assertFalse(root["deletion_enabled"])
        candidates = {item["path"]: item for item in entry["review_candidates"]}
        self.assertEqual(set(candidates), {old.parent.relative_to(self.root).as_posix(),
                                           recent.parent.relative_to(self.root).as_posix()})
        old_item = candidates[old.parent.relative_to(self.root).as_posix()]
        self.assertTrue(old_item["older_than_min_age"])
        self.assertTrue(protected.is_file())
        self.assertTrue(old.is_file())

    def test_active_runtime_is_flagged_as_protected(self):
        self.write("projects/example/runtime/__pycache__/code.pyc")
        result = module.inventory([self.root])
        candidate = result["roots"][0]["review_candidates"][0]
        self.assertEqual(candidate["protected_ancestors"], ["runtime"])
        self.assertFalse(candidate["eligible_for_deletion"])

    def test_symlink_escape_not_followed(self):
        if os.name == "nt":
            self.skipTest("Windows symlink privileges are not guaranteed")
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (outside / "secret").write_bytes(b"x" * 1000)
        (self.root / "linked").symlink_to(outside, target_is_directory=True)
        result = module.inventory([self.root])["roots"][0]
        self.assertEqual(result["skipped_symlinks"], 1)
        self.assertEqual(result["apparent_bytes"], 0)
        self.assertTrue((outside / "secret").exists())

    def test_rejects_symlink_root_and_overlapping_roots(self):
        if os.name == "nt":
            self.skipTest("Windows symlink privileges are not guaranteed")
        link = self.root / "link"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(module.InventoryError):
            module.inventory([link])
        nested = self.root / "nested"
        nested.mkdir()
        with self.assertRaises(module.InventoryError):
            module.inventory([self.root, nested])

    def test_json_output_is_non_destructive(self):
        self.write("build/generated", b"123")
        with patch("sys.stdout") as stdout:
            self.assertEqual(module.main(["--root", str(self.root), "--json"]), 0)
        result = json.loads("".join(call.args[0] for call in stdout.write.call_args_list))
        self.assertFalse(result["deletion_enabled"])
        self.assertEqual(result["roots"][0]["total_review_candidates"], 1)
        self.assertTrue((self.root / "build" / "generated").exists())

    def test_invalid_ranges_are_rejected(self):
        for kwargs in ({"min_age_days": -1}, {"limit": 0}, {"max_entries": module.MAX_ENTRIES + 1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(module.InventoryError):
                module.inventory([self.root], **kwargs)


    def test_explicit_roots_and_provider_boundaries_precede_enumeration(self):
        provider = self.root / "Library/CloudStorage/Synthetic/nested"
        provider.mkdir(parents=True)
        unrelated = self.home / "private"
        unrelated.mkdir()
        with patch("os.scandir", side_effect=AssertionError("unexpected enumeration")):
            for root in (self.home, Path(self.home.anchor), unrelated, provider, self.root / ".."):
                with self.assertRaises(module.InventoryError):
                    module.inventory([root])
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                module.main([])
        with patch("os.scandir", wraps=os.scandir) as walk:
            report = module.inventory([self.root])["roots"][0]
        self.assertEqual(walk.call_count, 2)
        self.assertFalse(report["complete"])
        self.assertIsNone(report["allocated_bytes"])
        self.assertEqual(report["errors"][0]["error"], "provider_boundary")

    @unittest.skipIf(os.name == "nt", "symlinks require extra privileges on Windows")
    def test_ancestor_link_cannot_switch_an_allowed_root(self):
        outside = self.home / "Library/CloudStorage/Synthetic"
        (outside / "nested").mkdir(parents=True)
        (self.root / "alias").symlink_to(outside, target_is_directory=True)
        with patch("os.scandir", side_effect=AssertionError("followed an alias")):
            with self.assertRaises(module.InventoryError):
                module.inventory([self.root / "alias/nested"])

    def test_protected_selected_root_and_default_output_privacy(self):
        path = self.write("project-one/RUNTIME/build/private-name.bin")
        selected = path.parents[1]
        for args in ([], ["--json"]):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(module.main(["--root", str(selected), *args]), 0)
            for private in (self.home.name, "project-one", path.name):
                self.assertNotIn(private, output.getvalue())
        entry = json.loads(output.getvalue())["roots"][0]
        self.assertEqual(entry["review_candidates"][0]["protected_ancestors"], ["runtime"])
        self.assertFalse(entry["review_candidates"][0]["eligible_for_deletion"])
        with redirect_stdout(io.StringIO()) as output:
            module.main(["--root", str(selected), "--relative-paths", "--json"])
        private = json.loads(output.getvalue())["roots"][0]
        self.assertEqual(private["largest_files"][0]["path"], "build/private-name.bin")
        self.assertNotIn(self.home.name, output.getvalue())

    def test_allocated_bytes_count_a_hard_link_once_when_available(self):
        path = self.write("original", b"x" * 8192)
        os.link(path, self.root / "alias")
        root = module.inventory([self.root])["roots"][0]
        self.assertEqual(root["apparent_bytes"], 16384)
        blocks = getattr(path.stat(), "st_blocks", None)
        self.assertEqual(root["allocated_bytes"], None if blocks is None else blocks * 512)

    def test_traversal_budget_is_shared_and_incomplete_is_not_zero(self):
        for folder in ("one", "two"):
            for i in range(4):
                self.write(f"{folder}/{i}")
        roots = [self.root / folder for folder in ("one", "two")]
        first, second = module.inventory(roots, limit=1, max_entries=2)["roots"]
        self.assertEqual([first["entries_examined"], second["entries_examined"]], [2, 0])
        for item in (first, second):
            self.assertFalse(item["complete"])
            self.assertIsNone(item["apparent_bytes"])
            self.assertIsNone(item["allocated_bytes"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(module.main(["--root", str(roots[0]), "--max-entries", "1"]), 1)
        with patch.object(module, "MAX_DEPTH", 1):
            self.write("build/deeper/file")
            result = module.inventory([self.root])["roots"][0]
            self.assertFalse(result["complete"])
            self.assertIsNone(result["review_candidates"][0]["older_than_min_age"])

    def test_dataless_reparse_and_mount_entries_are_never_opened(self):
        @contextmanager
        def boundaries(path, info, parent_fd):
            self.assertEqual(path, self.root)
            rows = []
            for values in ({"st_flags": module.DATALESS}, {"st_file_attributes": 0x400},
                           {"st_file_attributes": 0x1000}, {"st_dev": info.st_dev + 1}):
                entry = SimpleNamespace(name="private", stat=Mock(return_value=SimpleNamespace(
                    **({"st_mode": info.st_mode, "st_dev": info.st_dev, "st_ino": 1} | values))))
                rows.append(entry)
            yield None, rows

        with patch.object(module, "_entries", boundaries):
            row = module.inventory([self.root])["roots"][0]
        self.assertEqual(row["error_count"], 4)
        self.assertFalse(row["complete"])
        self.assertIsNone(row["allocated_bytes"])

    def test_missing_block_counts_and_directory_identity_change(self):
        path = self.write("fixture")
        info = path.stat()
        fields = ("st_mode", "st_ino", "st_dev", "st_size", "st_mtime")
        fake = SimpleNamespace(**{key: getattr(info, key) for key in fields})
        entry = SimpleNamespace(name="fixture", stat=Mock(return_value=fake))

        @contextmanager
        def without_blocks(*_):
            yield None, [entry]

        with patch.object(module, "_entries", without_blocks):
            row = module.inventory([self.root])["roots"][0]
        self.assertTrue(row["complete"])
        self.assertIsNone(row["allocated_bytes"])
        self.assertEqual(row["apparent_bytes"], 4)
        with patch.object(module, "BY_FD", False), patch("os.path.samestat", return_value=False), \
                patch("os.scandir", side_effect=AssertionError("opened a replaced directory")):
            changed = module.inventory([self.root])["roots"][0]
        self.assertFalse(changed["complete"])
        self.assertIsNone(changed["allocated_bytes"])


if __name__ == "__main__":
    unittest.main()
