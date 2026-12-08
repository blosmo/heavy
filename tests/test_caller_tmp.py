"""heavy's own temp files on a Linux caller go to the disk, not to /tmp (tmpfs)."""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
import heavy


class CallerTmp(unittest.TestCase):
    def test_linux_uses_data_tmp_and_the_switch_keeps_the_old_place(self):
        saved = tempfile.tempdir
        try:
            with tempfile.TemporaryDirectory() as data, mock.patch.object(heavy, "DATA", data), \
                    mock.patch.object(sys, "platform", "linux"):
                self.assertEqual(heavy.caller_tmp_setup(), os.path.join(data, "tmp"))
                self.assertEqual(tempfile.gettempdir(), os.path.join(data, "tmp"))
                tempfile.tempdir = saved
                with mock.patch.dict(os.environ, {"HEAVY_CALLER_TMP": "0"}):
                    self.assertIsNone(heavy.caller_tmp_setup())
            with mock.patch.object(sys, "platform", "darwin"):
                self.assertIsNone(heavy.caller_tmp_setup())
        finally:
            tempfile.tempdir = saved


if __name__ == "__main__":
    unittest.main()
