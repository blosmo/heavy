"""Bun selection uses the job tree and the host's versioned runtime cache."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
from remote import cr_remote


class BunRuntime(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.tree = self.base / "tree"
        self.tree.mkdir()
        self.app = self.tree / "app"
        self.app.mkdir()
        self.cache = self.base / "bun"

    def install(self, version, executable=True):
        path = self.cache / ("v" + version) / "bin"
        path.mkdir(parents=True)
        binary = path / "bun"
        binary.touch()
        binary.chmod(0o755 if executable else 0o644)
        return str(path)

    def select(self):
        return cr_remote.job_bun_bin(self.tree, self.app, self.cache)

    def test_npm_tree_does_not_use_managed_bun(self):
        self.install("1.4.5")
        (self.tree / "package.json").write_text('{"packageManager":"npm@11.0.0"}')
        self.assertIsNone(self.select())

    def test_each_lockfile_uses_the_newest_executable_stable_release(self):
        self.install("1.4.8")
        newest = self.install("1.4.10")
        self.install("1.5.0", executable=False)
        self.install("2.0.0-canary")
        for lock in ("bun.lock", "bun.lockb"):
            with self.subTest(lock=lock):
                path = self.tree / lock
                path.touch()
                try:
                    self.assertEqual(self.select(), newest)
                finally:
                    path.unlink()

    def test_unversioned_package_manager_uses_installed_bun(self):
        installed = self.install("1.4.5")
        (self.app / "package.json").write_text('{"packageManager":"bun"}')
        self.assertEqual(self.select(), installed)

    def test_package_manager_pin_ignores_newer_versions_and_reads_integrity_metadata(self):
        pinned = self.install("1.4.5")
        self.install("1.4.6")
        (self.tree / "package.json").write_text(json.dumps({"packageManager": "bun@1.4.5+sha512.abc123"}))
        (self.app / "bun.lock").touch()
        self.assertEqual(self.select(), pinned)

    def test_missing_exact_version_never_uses_another_release(self):
        self.install("1.4.5")
        (self.tree / "package.json").write_text('{"packageManager":"bun@1.4.6"}')
        with self.assertRaisesRegex(RuntimeError, r"Bun 1[.]4[.]6.*not installed"):
            self.select()

    def test_missing_runtime_and_invalid_pin_report_configuration_errors(self):
        (self.tree / "bun.lockb").touch()
        with self.assertRaisesRegex(RuntimeError, "no Bun runtime is installed"):
            self.select()
        (self.tree / "package.json").write_text('{"packageManager":"bun@1"}')
        with self.assertRaisesRegex(ValueError, "must pin an exact version"):
            self.select()
