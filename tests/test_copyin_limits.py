"""the git-seed and remote-ref pack shipping of a small pack used a FIXED 180 s idle
limit and printed no progress, so a slow link ended every small pack as exit 30 (Web 2f41/0fe3: 40 min of lost
copy-ins). Now every call site reads sync.copyin_idle_s fresh, and the pack rsync prints progress."""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
import heavy


class Limits(unittest.TestCase):
    def test_same_host_copy_has_no_slot_and_remote_copy_still_does(self):
        host = heavy.AGENT_HOME_HOST
        cfg = {"sync": {"max_concurrent_per_host": 1, "adaptive_total": {"max_total": 0}}}
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(heavy, "CACHE", folder), \
                mock.patch.object(heavy, "caller_name", return_value=host):
            with heavy.sync_slot(host, cfg), heavy.sync_slot(host, cfg, max_wait=-1):
                self.assertFalse(os.path.exists(os.path.join(folder, "sync-%s-slot-0.lock" % host)))
            with heavy.sync_slot("remote", cfg):
                with self.assertRaises(heavy.SlotWaitTimeout), heavy.sync_slot("remote", cfg, max_wait=-1):
                    self.fail("a second remote copy acquired the only slot")

    def test_no_fixed_idle_limit_and_packs_print_progress(self):
        with open(os.path.join(ROOT, "router", "heavy.py")) as stream:
            text = stream.read()
        self.assertNotIn("idle_s=180", text)
        self.assertEqual(text.count("self.copy_in_rsync(cmd)"), 6)
        self.assertEqual(text.count('cmd = [RSYNC, "-W", "--info=progress2", "--timeout="'), 3)

    def test_copy_in_rsync_passes_the_current_idle_limit(self):
        backend = mock.Mock(cfg={"sync": {"copyin_idle_s": 180}})
        command = ["rsync"]
        with mock.patch.object(heavy, "load_cfg", return_value={"sync": {"copyin_idle_s": 600}}):
            with mock.patch.object(heavy, "run_rsync_bounded") as run:
                self.assertIs(heavy.SSHBackend.copy_in_rsync(backend, command), run.return_value)
        run.assert_called_once_with(command, text=True, idle_s=600.0)

    def test_limits_are_read_fresh(self):
        with mock.patch.object(heavy, "load_cfg", lambda: {"sync": {"copyin_idle_s": 600, "rsync_io_timeout_s": 600}}):
            self.assertEqual(heavy.copyin_idle({"sync": {"copyin_idle_s": 180}}), 600.0)
            self.assertEqual(heavy.rsync_io_timeout({"sync": {"rsync_io_timeout_s": 120}}), 600)
        with mock.patch.object(heavy, "load_cfg", side_effect=OSError("no config")):
            self.assertEqual(heavy.copyin_idle({"sync": {"copyin_idle_s": 240}}), 240.0)

    def test_a_slow_copy_that_moves_bytes_passes_and_a_silent_one_ends(self):
        moving = [sys.executable, "-c", "import sys,time\nfor i in range(8):\n    print('%d%%' % i, flush=True); time.sleep(0.25)"]
        self.assertEqual(heavy.run_rsync_bounded(moving, text=True, idle_s=1.0).returncode, 0)   # 2 s total > 1 s limit
        silent = [sys.executable, "-c", "import time; time.sleep(3)"]
        self.assertEqual(heavy.run_rsync_bounded(silent, text=True, idle_s=1.0).returncode, 30)


class CopyInPath(unittest.TestCase):
    def test_the_home_host_copies_in_with_plain_rsync(self):
        home = mock.Mock(name="home")
        home.name, home.m = heavy.AGENT_HOME_HOST, {"max_concurrent_copyins": 3}
        self.assertEqual(heavy.SSHBackend.copy_in_rsync_path(home, "/a dir", protect=True),
                         "--rsync-path=test ! -L '/a dir' && mkdir -p '/a dir' && rsync")
        home.remote_command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
