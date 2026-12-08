"""the host sample carries the capability verdicts that heavy's probes left on the
host (no new probe runs), so the queue can tell the watcher which capability a host lost (a host that lost
Docker for hours was otherwise reported by nobody)."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router", "remote"))
import cr_remote


class SampleCaps(unittest.TestCase):
    def sample_rows(self, rows):
        with tempfile.TemporaryDirectory() as tmp:
            caps = os.path.join(tmp, "caps.json")
            with open(caps, "w") as stream:
                json.dump(rows, stream)
            return cr_remote.sample_caps(100000, caps, os.path.join(tmp, "no-docker"))

    def test_newest_verdict_wins_in_either_cache_order(self):
        name = "tool_git_lfs"
        for newer_ok in (True, False):
            rows = [
                ("new-command-hash", {"name": name, "t": 99990.8, "v": {"ok": newer_ok, "error": "exit 1"}}),
                ("old-command-hash", {"name": name, "t": 99990.2, "v": {"ok": not newer_ok, "error": "exit 2"}}),
            ]
            expected = {name: {"ok": newer_ok, "age_s": 9, "error": None if newer_ok else "exit 1"}}
            for order in (rows, rows[::-1]):
                with self.subTest(newer_ok=newer_ok, first_hash=order[0][0]):
                    self.assertEqual(self.sample_rows(dict(order)), expected)

    def test_a_node_need_probe_is_not_a_host_capability(self):
        rows = {"a": {"name": "tool_docker", "t": 99990, "v": {"ok": True}},
                "b": {"name": "node@26.13.1", "t": 99990, "v": {"ok": False, "error": "exit 127"}},
                "c": {"name": "node@22.23.4", "t": 99990, "v": {"ok": True}}}
        self.assertEqual(self.sample_rows(rows), {"tool_docker": {"ok": True, "age_s": 10, "error": None}})

    def test_equal_times_use_the_greatest_cache_key_and_missing_times_rank_last(self):
        rows = [
            ("a", {"name": "tie", "t": 99999, "v": {"ok": False}}),
            ("b", {"name": "tie", "t": 99999, "v": {"ok": True}}),
            ("c", {"name": "tie", "v": {"ok": False}}),
            ("d", {"name": "undated", "v": {"ok": True}}),
        ]
        expected = {"tie": {"ok": True, "age_s": 1, "error": None},
                    "undated": {"ok": True, "age_s": None, "error": None}}
        for order in (rows, rows[::-1]):
            with self.subTest(first_hash=order[0][0]):
                self.assertEqual(self.sample_rows(dict(order)), expected)

    def test_invalid_entries_do_not_mask_other_verdicts(self):
        got = self.sample_rows({
            "before": {"name": "before", "t": 99999, "v": {"ok": True}},
            "null": None,
            "empty": {},
            "empty-verdict": {"name": "after", "t": 100000, "v": {}},
            "invalid-verdict": {"name": "after", "t": 100000, "v": {"ok": "false"}},
            "invalid-time": {"name": "after", "t": "invalid", "v": {"ok": False}},
            "nan-time": {"name": "after", "t": "NaN", "v": {"ok": False}},
            "invalid-name": {"name": ["after"], "t": 100000, "v": {"ok": False}},
            "after": {"name": "after", "t": 99998, "v": {"ok": True}},
        })
        self.assertEqual(got, {"before": {"ok": True, "age_s": 1, "error": None},
                               "after": {"ok": True, "age_s": 2, "error": None}})

    def test_named_fresh_verdicts_and_docker_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            caps, docker = os.path.join(tmp, "caps.json"), os.path.join(tmp, "docker.json")
            now = 100000.0
            with open(caps, "w") as stream:
                json.dump({"a": {"t": now - 30, "name": "tool_docker", "v": {"ok": False, "error": "docker: not found"}},
                           "b": {"t": now - 30, "name": "gate_browser", "v": {"ok": True, "error": None}},
                           "c": {"t": now - 30, "v": {"ok": True}},                                  # an old entry: no name
                           "d": {"t": now - 5000, "name": "tool_java", "v": {"ok": True}},          # stale
                           "e": {"t": now - 1, "name": "tool_git_lfs", "v": {"ok": False, "error": "probe pending"}}}, stream)
            with open(docker, "w") as stream:
                json.dump({"t": now - 10, "live": False}, stream)
            got = cr_remote.sample_caps(now, caps, docker)
            self.assertEqual(sorted(got), ["docker_live", "gate_browser", "tool_docker"])
            self.assertEqual(got["tool_docker"], {"ok": False, "age_s": 30, "error": "docker: not found"})
            self.assertEqual(got["docker_live"]["ok"], False)
            self.assertEqual(cr_remote.sample_caps(now, os.path.join(tmp, "none"), os.path.join(tmp, "none")), {})

    def test_a_refreshed_verdict_reaches_the_sample_by_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            caps = os.path.join(tmp, "caps.json")
            probes = {"tool_yes": "true", "tool_no": "echo gone >&2; exit 3"}
            with mock.patch.object(cr_remote, "CAP_CACHE", caps), \
                    mock.patch.dict(os.environ, {"CR_CAP_PROBES": json.dumps({"scope": "live", "probes": probes})}):
                cr_remote.cmd_cap_refresh()
            got = cr_remote.sample_caps(None, caps, os.path.join(tmp, "none"))
        self.assertEqual(sorted(got), ["tool_no", "tool_yes"])
        self.assertEqual((got["tool_yes"]["ok"], got["tool_no"]["ok"], got["tool_no"]["error"]), (True, False, "gone"))

    def test_admission_probe_does_not_wait_for_cold_diagnostics(self):
        used = cr_remote.MEM_TOP_FROM_PCT
        with mock.patch.object(cr_remote.os, "access", return_value=True), \
                mock.patch.object(cr_remote, "cached_docker_live", return_value=None), \
                mock.patch.object(cr_remote, "cached_mem_top", return_value=None), \
                mock.patch.object(cr_remote, "start_probe_details") as refresh, \
                mock.patch.object(cr_remote, "docker_live", side_effect=AssertionError("synchronous Docker")), \
                mock.patch.object(cr_remote, "mem_top", side_effect=AssertionError("synchronous top")):
            tools, top = cr_remote.probe_details(used)
        self.assertIn("git", tools)
        self.assertNotIn("docker", tools)
        self.assertIsNone(top)
        refresh.assert_called_once_with(True, True)

    def test_admission_probe_reports_fresh_diagnostics(self):
        holders = [{"name": "python", "gb": 8.0, "n": 2}]
        with mock.patch.object(cr_remote.os, "access", return_value=True), \
                mock.patch.object(cr_remote, "cached_docker_live", return_value=True), \
                mock.patch.object(cr_remote, "cached_mem_top", return_value=holders), \
                mock.patch.object(cr_remote, "start_probe_details") as refresh:
            tools, top = cr_remote.probe_details(cr_remote.MEM_TOP_FROM_PCT)
        self.assertIn("docker", tools)
        self.assertEqual(top, holders)
        refresh.assert_not_called()

    def test_the_sample_line_has_caps(self):
        state = {}
        line = cr_remote.host_sample(None, state)
        self.assertIn("caps", line)
        self.assertIsInstance(line["caps"], dict)


if __name__ == "__main__":
    unittest.main()
