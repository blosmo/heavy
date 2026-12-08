"""--lane NAME and COMPUTE_LANE are checked; a wrong lane name is an error, not `work`."""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "router"))
import heavy


class QueueLane(unittest.TestCase):
    def test_lane_names(self):
        for name in ("batch", "work", "gate", "release", "hotfix", "revert", "BATCH", " batch "):
            self.assertIsNone(heavy.queue_lane_problem(name), name)
        self.assertIsNone(heavy.queue_lane_problem(None))
        self.assertIsNone(heavy.queue_lane_problem(""))
        self.assertIn("unknown queue lane", heavy.queue_lane_problem("bach"))
        self.assertIn("batch", heavy.queue_lane_problem("slow"))

    def test_minus_e_is_not_the_lane(self):
        self.assertIn("--lane batch", heavy.queue_lane_problem(None, {"COMPUTE_LANE": "batch"}))
        self.assertIsNone(heavy.queue_lane_problem("batch", {"OTHER": "1"}))

    def test_the_names_are_the_lanes_of_the_queue_client(self):
        self.assertEqual(heavy.QUEUE_LANES, frozenset({"batch", "gate", "hotfix", "release", "revert", "work"}))

    def test_cli_lane_overrides_the_inherited_lane(self):
        def observe_lane(*args):
            self.assertEqual(heavy.job_queue_lane({}), "gate")
            return 0

        argv = ["heavy", "--lane", "gate", "--proof", "--", "/bin/true"]
        with patch.dict(os.environ, {"COMPUTE_LANE": "work"}, clear=True), patch.object(sys, "argv", argv), \
                patch.object(heavy, "load_cfg", return_value={}), patch.object(heavy, "refresh_copy_hygiene"), \
                patch.object(heavy, "git_root", return_value=None), \
                patch.object(heavy, "ref_job_begin", side_effect=observe_lane) as begin:
            self.assertEqual(heavy._main(), 0)
        begin.assert_called_once()


if __name__ == "__main__":
    unittest.main()
