"""Collect timing evidence from the test stream without treating assertions as timeouts."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
import work_timing
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


class WorkTiming(unittest.TestCase):
    def test_node_workload_files_in_shell_and_direct_commands(self):
        self.assertEqual(work_timing.test_files("node --test ./tests/lobby.mjs tests/shop.mjs"),
                         ["tests/lobby.mjs", "tests/shop.mjs"])
        self.assertEqual(work_timing.test_files("bash -c 'node --test \"$1\"' batch tests/lobby.mjs"),
                         ["tests/lobby.mjs"])
        self.assertEqual(work_timing.test_files("cat tests/lobby.mjs"), [])

    def test_hook_timeout_survives_output_chunks_and_real_failures_do_not_mark_files(self):
        tap = b"""not ok 1 - room setup
  ---
  location: '/job/tests/lobby.mjs:1:1'
  failureType: 'hookFailed'
  error: 'Pip timed out waiting for a message'
  ...
not ok 2 - assertion
  ---
  location: '/job/tests/shop.mjs:1:1'
  failureType: 'testCodeFailure'
  error: 'expected timed out'
  ...
not ok 3 - failed hook that is not a timeout
  ---
  location: '/job/tests/other.mjs:1:1'
  failureType: 'hookFailed'
  error: 'socket closed'
  ...
"""
        parser = work_timing.TestTimeouts()
        for at in range(0, len(tap), 31):
            parser.feed(tap[at:at + 31])
        self.assertEqual(parser.files, {"tests/lobby.mjs"})
        # every located failure names its file for the per-file load line in CIQ
        self.assertEqual(parser.failed, {"tests/lobby.mjs", "tests/shop.mjs", "tests/other.mjs"})

    def test_a_passing_stream_names_no_failed_file(self):
        parser = work_timing.TestTimeouts()
        parser.feed(b"ok 1 - room setup\n  ---\n  duration_ms: 12\n  ...\nnot ok 2 - no location\n  ---\n  ...\n")
        self.assertEqual((parser.files, parser.failed), (set(), set()))


class TimingRowFacts(unittest.TestCase):
    """the timing row carries the per-file outcome and the measured host load."""

    def test_the_row_has_the_files_the_failures_and_the_load(self):
        import json
        import os
        import tempfile
        from unittest.mock import patch
        import heavy
        rec = {"job": "j", "host": T("{linux1}"), "exit": 1, "test_files": ["tests/a.test.mjs"],
               "test_failed_files": ["tests/a.test.mjs"], "host_load_max": 43.82, "host_ncpu": 32}
        with tempfile.TemporaryDirectory() as folder, patch.object(heavy, "DATA", folder), \
                patch.object(heavy, "LOG", os.path.join(folder, "jobs.log")), \
                patch.object(heavy, "TIMING_LOG", os.path.join(folder, "jobs-timing.log")):
            heavy.log_job(rec)
            with open(os.path.join(folder, "jobs-timing.log")) as stream:
                row = json.loads(stream.read())
        self.assertEqual((row["test_files"], row["test_failed_files"], row["host_load_max"], row["host_ncpu"]),
                         (["tests/a.test.mjs"], ["tests/a.test.mjs"], 43.82, 32))
