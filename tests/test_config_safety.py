"""A machines.<x>.jobs block with only lane_off switched on the strict job rule (a jobs block allows no requirement
without requirements_ok), so that host refused every browser job. Now (1) machines.<x>.lane_off closes lanes with no
job rule, (2) `heavy config-check FILE` reports such a fault of a routing.json on stderr with an exit code, so an
operator can check a file before it is installed."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
import heavy
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)

LANES = {"*": ["hotfix", "gate", "work", "batch"]}
BROWSER_JOB = {"cmd": "npx playwright test e2e/a.spec.ts", "job_class": "browser", "requirements": ["browser"],
               "env_keys": [], "root": "/tmp/x", "repo_key": T("example__{web}"), "release": True}


class ConfigSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with open(os.path.join(ROOT, "config", "routing.json")) as stream:
            self.base = json.load(stream)

    def routing(self, machine):
        """A routing.json whose {mini2} entry also has the keys of machine."""
        data = json.loads(json.dumps(self.base))
        data["machines"][T("{mini2}")].update(machine)
        path = os.path.join(self.tmp.name, "routing.json")
        with open(path, "w") as stream:
            json.dump(data, stream)
        return path, data

    def test_machine_lane_off_closes_lanes_without_the_job_rule(self):
        _, cfg = self.routing({"lane_off": LANES})
        with mock.patch.object(heavy, "job_queue_lane", lambda job: "release" if job.get("release") else "gate"):
            self.assertIsNone(heavy.host_job_refusal(T("{mini2}"), cfg, dict(BROWSER_JOB)))     # a browser job: offered
            gate = dict(BROWSER_JOB, release=False)
            self.assertEqual(heavy.host_job_refusal(T("{mini2}"), cfg, gate),
                             T("{mini2}: gate lane of example__{web} not offered"))

    def check(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = heavy.cmd_config_check(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_config_check(self):
        code, out, err = self.check(self.routing({"jobs": {"lane_off": LANES}})[0])
        self.assertEqual((code, out), (1, ""))
        self.assertIn(T("PROBLEM: machines.{mini2}.jobs has no requirements_ok"), err)
        code, out, err = self.check(self.routing({"lane_off": LANES})[0])
        self.assertEqual((code, out), (0, ""), err)
        self.assertIn("ok (routing.json", err)
        code, _, err = self.check(self.routing({"lane_off": {"*": ["gates"]}})[0])
        self.assertEqual(code, 1)
        self.assertIn("lanes must be a list of", err)
        code, out, err = self.check(os.path.join(ROOT, "config", "routing.json"))      # every caller's set
        self.assertEqual((code, out), (0, ""), err)
        self.assertEqual(self.check()[0], 2)
        self.assertEqual(self.check(os.path.join(self.tmp.name, "missing.json"))[0], 2)

    def test_config_check_refuses_a_file_that_is_not_a_routing_config(self):
        # The host overlay file (temporary-hosts.json) is no longer a config source.
        path = os.path.join(self.tmp.name, "temporary-hosts.json")
        with open(path, "w") as stream:
            json.dump({"enabled": True, "set": {"never_use_hosts": []}}, stream)
        code, out, err = self.check(path)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("not a routing.json", err)

    def test_config_check_runs_without_reading_the_live_config(self):
        # `heavy config-check` must work while the installed config is broken
        argv = ["heavy", "config-check", self.routing({"jobs": {"lane_off": LANES}})[0]]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(heavy, "load_cfg", side_effect=AssertionError("config-check read the live config")), \
                mock.patch.object(heavy.sys, "argv", argv), redirect_stdout(out), redirect_stderr(err):
            code = heavy._main()
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertIn(T("PROBLEM: machines.{mini2}.jobs has no requirements_ok"), err.getvalue())


if __name__ == "__main__":
    unittest.main()
