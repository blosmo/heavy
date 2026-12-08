"""a lane that the caller names below the gate lane wins over pre-land marks.

This file is in tests/ and not in router/: deploy.py refuses a new file in a managed section after enrollment.
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
import heavy


class NamedLane(unittest.TestCase):
    def test_a_named_lower_lane_wins_over_pre_land_marks(self):
        f = heavy.named_lane_demotes
        self.assertTrue(f("batch", True, False, False))
        self.assertTrue(f(" Work ", True, False, False))

    def test_no_change_without_marks_or_without_a_lower_lane(self):
        f = heavy.named_lane_demotes
        self.assertFalse(f("batch", False, False, False))
        for lane in ("", None, "gate", "release", "hotfix", "nonsense"):
            self.assertFalse(f(lane, True, False, False), lane)

    def test_release_and_hotfix_jobs_keep_their_rules(self):
        f = heavy.named_lane_demotes
        self.assertFalse(f("batch", True, True, False))
        self.assertFalse(f("batch", True, False, True))

    def test_the_wiring_in_main(self):
        with open(os.path.join(ROOT, "router", "heavy.py")) as stream:
            source = stream.read()
        self.assertIn("lane_demoted = named_lane_demotes(named_lane, preland or lane_job(cmdstr, extra_env), hotfix, release)", source)
        self.assertIn("effective_gate = preland or (not lane_demoted and lane_job(cmdstr, extra_env))", source)
        self.assertIn("lane=effective_gate", source)
        self.assertIn("if effective_gate:", source)



if __name__ == "__main__":
    unittest.main()
