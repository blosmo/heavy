"""A runner publishes its running record whole, and never registers inside cleanup's copy name lock."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "router"))
from remote import cr_remote

RUNNER = ROOT / "router" / "remote" / "cr_remote.py"


def stop(process):
    if process.poll() is None:
        process.kill()
    process.communicate()


class RunnerRegister(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)

    def test_runner_does_not_register_while_cleanup_holds_the_copy_name(self):
        base = self.tmp / "base"
        node = base / "node" / "v22.23.4" / "bin"
        node.mkdir(parents=True)
        (node / "node").touch()
        job = "20261204030000-0c3a"
        header = {"job_id": job, "wt_name": "web", "manifest_len": 0, "rel_cwd": ".", "default_node": "22.23.4",
                  "no_install": True, "cpus": 1, "argv": ["/bin/echo", "copy-race-ran"]}
        record = base / "running" / (job + ".json")
        with mock.patch.object(cr_remote, "BASE", str(base)), cr_remote.copy_reservation_lock("web"):
            runner = subprocess.Popen([sys.executable, "-B", str(RUNNER), "run"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                      env=dict(os.environ, CR_REMOTE_BASE=str(base)))
            self.addCleanup(stop, runner)
            runner.stdin.write(json.dumps(header) + "\n")
            runner.stdin.flush()
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and not record.exists():
                time.sleep(0.05)
            self.assertFalse(record.exists(), "runner registered inside cleanup's copy name lock")
        self.assertEqual(runner.wait(timeout=30), 0, runner.stderr.read())
        self.assertIn("copy-race-ran", runner.stdout.read().splitlines())

    def test_running_record_is_never_seen_partial(self):
        base = self.tmp / "base"
        node = base / "node" / "v22.23.4" / "bin"
        node.mkdir(parents=True)
        (node / "node").touch()
        go = self.tmp / "go"
        job = "20261204020000-0c7a"
        header = {"job_id": job, "wt_name": "web", "manifest_len": 0, "rel_cwd": ".", "default_node": "22.23.4",
                  "no_install": True, "cpus": 1, "argv": ["/bin/sh", "-c", 'while [ ! -e "$0" ]; do sleep 0.02; done', str(go)],
                  "cpu_family_p90": [[n, n / 7.0] for n in range(20000)]}
        runner = subprocess.Popen([sys.executable, "-B", str(RUNNER), "run"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  env=dict(os.environ, CR_REMOTE_BASE=str(base)))
        self.addCleanup(stop, runner)
        runner.stdin.write(json.dumps(header) + "\n")
        runner.stdin.flush()
        record, phases, partial = base / "running" / (job + ".json"), set(), 0
        deadline = time.monotonic() + 30
        while runner.poll() is None:
            try:
                text = record.read_text()
            except FileNotFoundError:
                continue
            try:
                phases.add(json.loads(text)["phase"])
            except ValueError:
                partial += 1
            if "run" in phases or time.monotonic() > deadline:
                go.touch()
        self.assertEqual(runner.returncode, 0, runner.stderr.read())
        self.assertEqual(partial, 0, "a reader saw a partial running record")
        self.assertEqual(phases, {"prepare", "run"})
        self.assertEqual(sorted(os.listdir(base / "running")), [])


if __name__ == "__main__":
    unittest.main()
