"""Regression tests for deterministic V4 release packaging."""

from __future__ import annotations

import shutil
import tempfile
import unittest
import zipfile
from unittest import mock
from pathlib import Path

from build_release import (ARCHIVE_NAME, CHECKSUM_NAME, PACKAGE_FILES, ZIP_TIMESTAMP, audit_sources, create_release,
                           reset_inherited_permissions, sha256)


ROOT = Path(__file__).resolve().parent.parent


class ReleasePackagingTests(unittest.TestCase):
    def copy_runtime(self, target: Path) -> Path:
        root = target / "runtime"
        for relative in PACKAGE_FILES:
            source = ROOT / relative
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        # audit_sources expects the same canonical root that create_release supplies.
        return root.resolve(strict=True)

    def test_package_audit_accepts_aliased_temp_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Exercise two names for one directory even when Windows 8.3 names are disabled.
            child = Path(tmp) / "child"
            child.mkdir()
            root = self.copy_runtime(child / "..")
            self.assertEqual(set(audit_sources(root)), set(PACKAGE_FILES))

    @mock.patch("build_release.subprocess.run")
    def test_windows_release_permissions_are_reset_to_parent_acl(self, run: mock.Mock) -> None:
        run.return_value.returncode = 0
        reset_inherited_permissions(Path("release.zip"), platform="nt")
        run.assert_called_once_with(
            ["icacls", "release.zip", "/reset", "/Q"],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_allowlist_excludes_state_and_build_artifacts(self) -> None:
        self.assertIn("tools/v4_core.py", PACKAGE_FILES)
        self.assertFalse(any(relative.endswith("3_core.py") for relative in PACKAGE_FILES))
        for relative in PACKAGE_FILES:
            self.assertFalse(relative.startswith(("release/", ".v" + "3-", ".v4-")))
            self.assertNotIn("__pycache__", relative)
            self.assertFalse(relative.endswith(".pyc"))

    def test_archive_is_deterministic_and_matches_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            first_archive, first_checksum = create_release(ROOT, Path(first))
            second_archive, second_checksum = create_release(ROOT, Path(second))
            self.assertEqual(first_archive.name, ARCHIVE_NAME)
            self.assertEqual(first_checksum.name, CHECKSUM_NAME)
            self.assertEqual(first_archive.read_bytes(), second_archive.read_bytes())
            self.assertEqual(first_checksum.read_bytes(), second_checksum.read_bytes())
            digest = sha256(first_archive)
            self.assertEqual(first_checksum.read_text(encoding="ascii"), f"{digest}  {ARCHIVE_NAME}\n")
            with zipfile.ZipFile(first_archive, "r") as archive:
                self.assertEqual(archive.namelist(), list(PACKAGE_FILES))
                self.assertIsNone(archive.testzip())

    def test_portable_zip_does_not_depend_on_local_compressor(self) -> None:
        with tempfile.TemporaryDirectory() as output, mock.patch.object(zipfile, "zlib", None, create=True):
            path, _ = create_release(ROOT, Path(output))
            with zipfile.ZipFile(path) as archive:
                for entry in archive.infolist():
                    self.assertEqual(entry.compress_type, zipfile.ZIP_STORED)
                    self.assertEqual(entry.date_time, ZIP_TIMESTAMP)
                    self.assertEqual((entry.create_system, entry.external_attr), (3, 0o100644 << 16))
                    self.assertEqual(archive.read(entry), (ROOT / entry.filename).read_bytes())

    def test_local_references_do_not_change_core_archive(self) -> None:
        with (tempfile.TemporaryDirectory() as source_dir,
              tempfile.TemporaryDirectory() as first,
              tempfile.TemporaryDirectory() as second):
            root = self.copy_runtime(Path(source_dir))
            first_archive, first_checksum = create_release(root, Path(first))
            (root / "references" / "local-reference.pdf").write_bytes(b"local-only reference\n")
            second_archive, second_checksum = create_release(root, Path(second))
            self.assertEqual(first_archive.read_bytes(), second_archive.read_bytes())
            self.assertEqual(first_checksum.read_bytes(), second_checksum.read_bytes())

    def test_generated_runtime_state_still_blocks_release(self) -> None:
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as output:
            root = self.copy_runtime(Path(source_dir))
            (root / "characters" / "pc-01.md").write_text("generated state\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "Generated runtime state is present in characters/"):
                create_release(root, Path(output))


if __name__ == "__main__":
    unittest.main()
