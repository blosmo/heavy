"""on a mini a project with no .node-version gets a Node that meets its package.json engines.node."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

# This file is in tests/ and not in router/: deploy.py refuses a new file in a managed section after enrollment.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "router", "remote"))
import cr_remote


class NodeEngines(unittest.TestCase):
    def setUp(self):
        self.base = cr_remote.BASE
        self.temp = tempfile.TemporaryDirectory(prefix="node-engines-test-")
        cr_remote.BASE = os.path.join(self.temp.name, "base")
        for version in ("v20.20.2", "v22.22.2", "v22.23.4", "v26.13.0"):
            os.makedirs(os.path.join(cr_remote.BASE, "node", version, "bin"))
            binary = os.path.join(cr_remote.BASE, "node", version, "bin", "node")
            open(binary, "w").close()
            os.chmod(binary, 0o755)
            os.symlink("node", os.path.join(os.path.dirname(binary), "npm"))
        self.addCleanup(cr_remote.node_releases.cache_clear)
        self.root = os.path.join(self.temp.name, "wt")
        os.makedirs(self.root)

    def tearDown(self):
        cr_remote.BASE = self.base
        self.temp.cleanup()

    def project(self, engines):
        with open(os.path.join(self.root, "package.json"), "w") as stream:
            json.dump({"name": "x", "engines": {"node": engines}} if engines else {"name": "x"}, stream)

    def select(self, default="22.22.2", cwd=None, **header):
        with patch.object(cr_remote.urllib.request, "urlopen", side_effect=AssertionError("unexpected Node download")):
            return cr_remote.job_node_version(dict(header, default_node=default), self.root, cwd or self.root)

    def pin(self, file, spec, directory=None):
        with open(os.path.join(directory or self.root, file), "w") as stream:
            stream.write(spec + "\n")

    def test_managed_job_uses_the_newest_complete_runtime_in_its_range(self):
        incomplete = os.path.join(cr_remote.BASE, "node", "v22.23.4", "bin", "npm")
        os.unlink(incomplete)
        self.pin(".node-version", "26.x")
        self.assertEqual(self.select(node_requirement="22.x"), "22.22.2")
        self.assertEqual(self.select(node_requirement="26.x"), "26.13.0")

    def test_managed_job_cannot_download_a_missing_runtime(self):
        for spec in ("25.x", "22.23.3"):
            with self.subTest(spec=spec), self.assertRaisesRegex(RuntimeError, "missing from the runner cache"):
                self.select(node_requirement=spec)

    def test_managed_job_does_not_reinstall_a_version_removed_after_placement(self):
        with patch.object(cr_remote.subprocess, "Popen", side_effect=AssertionError("unexpected download")):
            with self.assertRaisesRegex(RuntimeError, "disappeared from the runner cache"):
                cr_remote.ensure_node("25.0.0", cached_only=True)

    def test_node_version_selects_the_newest_installed_in_its_major(self):
        self.project("22.x")
        self.pin(".nvmrc", "22")
        self.pin(".node-version", "26.x")
        self.assertEqual(self.select(), "26.13.0")

    def test_nvmrc_selects_node_22_even_when_node_26_is_installed(self):
        self.project(">=22")
        self.pin(".nvmrc", "v22")
        subdir = os.path.join(self.root, "app")
        os.mkdir(subdir)
        self.assertEqual(self.select(cwd=subdir), "22.23.4")

    def test_engines_selects_the_newest_installed_that_satisfies_the_range(self):
        self.project(">=22.23.4 <23 || >=24.22.1 <25 || >=26.12.1")
        self.assertEqual(self.select(), "26.13.0")
        self.project(">=22 <23")
        self.assertEqual(self.select(), "22.23.4")

    def test_undeclared_job_ignores_legacy_defaults_and_never_queries_releases(self):
        with patch.object(cr_remote, "installed_node_versions", return_value=[]), \
                patch.object(cr_remote.urllib.request, "urlopen",
                             side_effect=AssertionError("unexpected Node release query")):
            for header in ({}, {"node_requirement": None, "default_node": "22"}):
                with self.subTest(header=header):
                    self.assertIsNone(cr_remote.job_node_version(header, self.root, self.root))
            self.project(None)
            self.assertIsNone(cr_remote.job_node_version({}, self.root, self.root))

    def test_existing_fleet_headers_keep_their_declared_runtime(self):
        for header, expected in (
            ({"node_requirement": "26.13.0", "default_node": "22.22.2"}, "26.13.0"),
            ({"node_requirement": "22.x", "default_node": "22.22.2"}, "22.23.4"),
        ):
            with self.subTest(header=header):
                self.assertEqual(cr_remote.job_node_version(header, self.root, self.root), expected)

    def test_a_header_from_an_older_caller_cannot_override_the_tree(self):
        self.pin(".node-version", "26.x")
        self.assertEqual(self.select(project_node="22.22.2"), "26.13.0")

    def test_exact_pin_keeps_its_patch(self):
        self.pin(".node-version", "22.22.2")
        self.assertEqual(self.select(), "22.22.2")

    def test_download_search_keeps_the_engines_range_when_no_installed_release_fits(self):
        import io
        self.project(">=26.20.0 <27")
        releases = [{"version": "v27.0.0"}, {"version": "v26.20.0"}, {"version": "v26.19.0"}]
        with patch.object(cr_remote.urllib.request, "urlopen", return_value=io.StringIO(json.dumps(releases))):
            self.assertEqual(cr_remote.job_node_version({}, self.root, self.root), "26.20.0")

    def test_the_range_reader(self):
        ok = cr_remote.node_engine_ok
        self.assertTrue(ok((22, 23, 4), ">=22.23.4 <23 || >=24.22.1 <25"))
        self.assertFalse(ok((22, 22, 2), ">=22.23.4 <23 || >=24.22.1 <25"))
        self.assertTrue(ok((24, 30, 0), ">=22.23.4 <23 || >=24.22.1 <25"))
        self.assertTrue(ok((22, 5, 0), "^22.1.0"))
        self.assertFalse(ok((23, 0, 0), "^22.1.0"))
        self.assertTrue(ok((22, 9, 9), "22.x"))
        self.assertTrue(ok((22, 1, 3), "~22.1.0"))
        self.assertFalse(ok((22, 2, 0), "~22.1.0"))
        self.assertTrue(ok((22, 0, 0), ">= 20"))
        self.assertTrue(ok((22, 23, 4), "<=22"))
        self.assertFalse(ok((22, 23, 4), ">22"))
        self.assertTrue(ok((26, 13, 0), "20 - 26.13"))
        self.assertFalse(ok((26, 14, 0), "20 - 26.13"))
        self.assertTrue(ok((26, 13, 0), "*"))
        self.assertFalse(ok((0, 1, 0), "^0.0.3"))
        self.assertIsNone(ok((22, 0, 0), "latest"))


if __name__ == "__main__":
    unittest.main()
