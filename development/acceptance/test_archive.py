"""Acceptance must fail before launching a candidate with changed content."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import zipfile

from .run import check_pristine, digest, unpack


class CandidateArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.zip = self.root / "candidate.zip"
        self.target = self.root / "runtime"
        self.files = {"SAVE.md": b"new", "tools/test.py": b"test", "trusted.py": b"launcher"}
        self.pins = {name: digest(data) for name, data in self.files.items()}

    def build(self, files):
        with zipfile.ZipFile(self.zip, "w") as archive:
            for name in sorted(files):
                archive.writestr(name, files[name])
        checksum = digest(self.zip.read_bytes())
        self.zip.with_suffix(".sha256").write_text(f"{checksum}  {self.zip.name}\n", encoding="ascii")
        return checksum

    def test_matching_sidecar_does_not_authorize_replaced_member(self):
        for name in self.files:
            with self.subTest(name=name):
                self.build({**self.files, name: b"replacement"})
                with self.assertRaisesRegex(ValueError, "differs from the checkout"):
                    unpack(self.zip, self.target, self.pins)
                self.assertFalse(self.target.exists())

    def test_unexpected_member_rejected_before_extraction(self):
        self.build({**self.files, "../outside": b"unexpected"})
        with self.assertRaisesRegex(ValueError, "Unexpected ZIP"):
            unpack(self.zip, self.target, self.pins)
        self.assertFalse(self.target.exists())
        self.assertFalse((self.root / "outside").exists())

    def test_wrong_external_digest_or_sidecar_prevents_unpacking(self):
        expected = self.build(self.files)
        with self.assertRaisesRegex(ValueError, "supplied SHA-256"):
            unpack(self.zip, self.target, self.pins, "0" * 64)
        self.zip.with_suffix(".sha256").write_text("stale", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "checksum file mismatch"):
            unpack(self.zip, self.target, self.pins, expected)
        self.assertFalse(self.target.exists())

    def test_detects_side_effects_on_pristine_template(self):
        expected = self.build(self.files)
        self.assertEqual(unpack(self.root, self.target, self.pins), expected)
        check_pristine(self.target, self.pins)
        (self.target / "SAVE.md").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "modified"):
            check_pristine(self.target, self.pins)
