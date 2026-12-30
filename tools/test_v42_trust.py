"""External integrity checks must precede import, including for the core itself."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from build_release import PACKAGE_FILES, audit_sources
from test_release import ReleasePackagingTests as _ReleaseHelpers

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("launcher", ROOT / "trusted.py")
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)
copy_runtime = _ReleaseHelpers.copy_runtime
del _ReleaseHelpers


class DistributionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = copy_runtime(self, Path(tmp.name))

    def manifest(self):
        expected = {name: hashlib.sha256((self.root / name).read_bytes()).hexdigest()
                    for name in PACKAGE_FILES if name not in {"TRUSTED.json", "trusted.py", "CAMPAIGN.md", "SAVE.md"}}
        return (json.dumps(expected, sort_keys=True, indent=2) + "\n").encode()

    def test_manifest_covers_all_distributed_code_and_instructions(self):
        raw = self.manifest()
        read = launcher.read_file

        def load(root, name):
            return raw if name == "TRUSTED.json" else read(root, name)

        with patch.object(launcher, "PIN", hashlib.sha256(raw).hexdigest()), patch.object(launcher, "read_file", load):
            sources = launcher.verify_sources(self.root)
            self.assertEqual(set(sources), {Path(f).stem for f in PACKAGE_FILES if f.startswith("tools/") and f.endswith(".py")})
            for name in ("tools/v4_core.py", "SETUP_GUIDE.md", "tools/dice.py", "tools/test_release.py",
                         "AGENTS.md", "tools/transaction_store.py", "tools/snapshot.py"):
                path = self.root / name
                original = path.read_bytes()
                with self.subTest(name=name):
                    path.write_bytes(original + b"\n")
                    with self.assertRaisesRegex(ValueError, "Fingerprint mismatch"):
                        launcher.verify_sources(self.root)
                    path.write_bytes(original)

    def test_replacement_between_metadata_lookup_and_read_is_rejected(self):
        name = "README.md"
        path = self.root / name
        substitute = self.root / "replacement.md"
        substitute.write_bytes(path.read_bytes())
        original_open = Path.open

        def swap(target, *args, **kwargs):
            if target == path:
                substitute.replace(target)
            return original_open(target, *args, **kwargs)

        with patch.object(Path, "open", swap), self.assertRaisesRegex(ValueError, "Distribution file changed"):
            launcher.read_file(self.root, name)

    def test_modified_manifest_itself_is_rejected(self):
        (self.root / "TRUSTED.json").write_bytes(b"{}\nchanged\n")
        with self.assertRaisesRegex(ValueError, "Unexpected TRUSTED"):
            launcher.verify_sources(self.root)

    def test_importer_compiles_verified_source_not_later_edits_or_caches(self):
        module = "runtime_model"
        path = self.root / "tools" / (module + ".py")
        loader = launcher.VerifiedModules(self.root, {module: path.read_bytes()})
        path.write_bytes(b"changed")
        obj = importlib.util.module_from_spec(loader.find_spec(module))
        loader.exec_module(obj)
        self.assertEqual(obj.FORMAT_VERSION, 4)
        self.assertIsNone(loader.find_spec("other"))

    def test_package_rejects_bom_and_crlf(self):
        path = self.root / "README.md"
        for data in (b"\xef\xbb\xbfheader\n", b"header\r\n"):
            path.write_bytes(data)
            with self.assertRaisesRegex(RuntimeError, "UTF-8"):
                audit_sources(self.root)
