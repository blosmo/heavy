"""heavy drained a host for two minutes with
"job directory is not writable" (more than once), while every job folder was writable. The probe's write test
caught OSError, and TimeoutError (the probe's 3 s SIGALRM bound) and InterruptedError are OSError subclasses: a SLOW
write read as "not writable" and heavy drained the host. Now only a real refusal (no permission, read-only, missing,
full) is False; slow or interrupted goes to disk_slow ("unavailable, retry"), which heavy does not drain."""
import errno
import os
import shutil
import signal
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router", "remote"))
import cr_remote


class Writable(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_writable_folder(self):
        self.assertEqual(cr_remote.bounded(3, cr_remote.writable_jobs, self.tmp), (True, None))

    def test_a_slow_write_is_slow_not_unwritable(self):
        def slow(*a, **k):
            time.sleep(2)
            raise AssertionError("not reached")
        with mock.patch.object(cr_remote.tempfile, "TemporaryFile", slow):
            value, slow_reason = cr_remote.bounded(0.2, cr_remote.writable_jobs, self.tmp)
        self.assertIsNone(value)                       # heavy: disk_slow -> "unavailable", no drain
        self.assertIn("timeout", slow_reason)

    def test_eintr_is_slow_and_a_real_refusal_is_false(self):
        with mock.patch.object(cr_remote.tempfile, "TemporaryFile", side_effect=InterruptedError(errno.EINTR, "x")):
            self.assertIsNone(cr_remote.bounded(1, cr_remote.writable_jobs, self.tmp)[0])
        with mock.patch.object(cr_remote.tempfile, "TemporaryFile", side_effect=PermissionError(errno.EACCES, "denied")):
            self.assertEqual(cr_remote.bounded(1, cr_remote.writable_jobs, self.tmp), (False, None))
        self.assertEqual(cr_remote.bounded(1, cr_remote.writable_jobs, os.path.join(self.tmp, "missing")), (False, None))


if __name__ == "__main__":
    unittest.main()
