"""one pre-land guard at a time does the renice duty; a second guard ends at once."""
import fcntl
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "router", "remote"))
import cr_remote


class Guard(unittest.TestCase):
    def test_a_second_guard_ends_while_one_is_on_duty(self):
        with tempfile.TemporaryDirectory() as base:
            calls = []
            def renice():
                calls.append(time.monotonic())
                return len(calls) < 3                       # the duty ends at the third call
            with patch.object(cr_remote, "BASE", base), patch.object(cr_remote, "process_footprint", lambda pid: None), \
                    patch.object(cr_remote, "preland_renice", renice), patch.object(cr_remote.time, "sleep", lambda s: None), \
                    patch.object(sys, "argv", ["cr_remote.py", "preland-guard", "1", "1"]):
                with open(os.path.join(base, "preland-guard.lock"), "a") as held:
                    fcntl.flock(held, fcntl.LOCK_EX)        # another guard is on duty
                    cr_remote.cmd_preland_guard()
                    self.assertEqual(calls, [])             # this guard ended and did no work
                cr_remote.cmd_preland_guard()               # the lock is free: this guard does the duty to its end
                self.assertEqual(len(calls), 3)

    def test_the_guard_waits_for_its_owner_first(self):
        with tempfile.TemporaryDirectory() as base:
            seen = []
            def footprint(pid):
                seen.append(pid)
                return ((pid, 7), 0) if len(seen) < 3 else None
            with patch.object(cr_remote, "BASE", base), patch.object(cr_remote, "process_footprint", footprint), \
                    patch.object(cr_remote, "preland_renice", lambda: False), patch.object(cr_remote.time, "sleep", lambda s: None), \
                    patch.object(sys, "argv", ["cr_remote.py", "preland-guard", "42", "7"]):
                cr_remote.cmd_preland_guard()
            self.assertEqual(seen, [42, 42, 42])


if __name__ == "__main__":
    unittest.main()
