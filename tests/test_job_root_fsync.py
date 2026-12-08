"""A host's job roots on its CI volume, a USB SSD (300 small fsync writes 1.01 s,
internal disk 0.03 s), made gate jobs fail on message time-outs, and the setting was rolled back. (1) A job-root folder is used only when its small fsync writes are within 3x the internal
disk; the check is in the host sample. (2) After such a rollback the reaper still removes the roots left in
<base>/job-roots once their jobs have ended, and never a running job's root."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router", "remote"))
import cr_remote


class Fsync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, self.tmp, True)
        p = mock.patch.object(cr_remote, "BASE", self.tmp); p.start(); self.addCleanup(p.stop)

    def test_a_usb_volume_slower_than_3x_is_refused_and_cached(self):
        times = {"/Volumes/CIVOL/router/job-roots": 1010.0, "/var/folders/T": 30.0}
        got = cr_remote.job_root_fsync("/Volumes/CIVOL/router/job-roots", measure=lambda p: times[p], internal="/var/folders/T")
        self.assertFalse(got["ok"])
        self.assertEqual((got["ms"], got["internal_ms"]), (1010.0, 30.0))
        again = cr_remote.job_root_fsync("/Volumes/CIVOL/router/job-roots", measure=lambda p: 0.0, internal="/var/folders/T")
        self.assertEqual(again["ms"], 1010.0)                        # cached for an hour, not measured again
        self.assertEqual(cr_remote.job_root_fsync_view()["ok"], False)  # the host sample shows it

    def test_a_fast_volume_is_used(self):
        times = {"/Volumes/CIVOL/router/job-roots": 32.0, "/var/folders/T": 30.0}
        self.assertTrue(cr_remote.job_root_fsync("/Volumes/CIVOL/router/job-roots", measure=lambda p: times[p],
                                                 internal="/var/folders/T")["ok"])

    def test_the_real_probe_measures(self):
        self.assertIsInstance(cr_remote.fsync_ms(self.tmp, n=3), float)
        self.assertEqual(os.listdir(self.tmp), [])                   # its folder is removed

    def test_the_mac_base_is_refused_when_the_check_fails(self):
        folder = os.path.join(self.tmp, "jr"); os.makedirs(folder)
        conf = os.path.join(self.tmp, "job-root-base"); open(conf, "w").write(folder + "\n")
        with mock.patch.object(cr_remote, "LINUX", False), mock.patch.object(cr_remote, "JOB_ROOT_CONF", conf), \
                mock.patch.object(cr_remote, "JOB_ROOT_MIN_FREE_GB", 0.0), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CR_JOB_ROOT_BASE", None)
            with mock.patch.object(cr_remote, "job_root_fsync", lambda p: {"ok": False}):
                self.assertIsNone(cr_remote.configured_job_root_base())
            with mock.patch.object(cr_remote, "job_root_fsync", lambda p: {"ok": True}):
                self.assertEqual(cr_remote.configured_job_root_base(), folder)


class ReapAfterRollback(unittest.TestCase):
    def test_roots_left_in_base_job_roots_are_reaped_and_running_ones_kept(self):
        tmp = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, tmp, True)
        roots = os.path.join(tmp, "job-roots"); os.makedirs(roots)
        old = time.time() - 7200
        for job in ("20260101143958-7db3", "20260101053406-b111"):
            path = os.path.join(roots, "compute-router-job-" + job, "tmp"); os.makedirs(path)
            for p in (path, os.path.dirname(path)):
                os.utime(p, (old, old))
        os.makedirs(os.path.join(tmp, "owners"))
        with open(os.path.join(tmp, "owners", "20260101143958-7db3.json"), "w") as stream:
            json.dump({"job": "20260101143958-7db3", "state": "finished"}, stream)
        with mock.patch.object(cr_remote, "BASE", tmp), mock.patch.object(cr_remote, "job_root_base", lambda: "/nonexistent"), \
                mock.patch.object(cr_remote, "remove_owned_tree", shutil.rmtree), \
                mock.patch.object(cr_remote, "os", wraps=os) as filesystem:
            filesystem.listdir.side_effect = lambda base: os.listdir(base) if base == roots else []
            out = cr_remote.reap_job_roots({"20260101053406-b111"}, dry=False, cwds=[])
        self.assertEqual([row["job"] for row in out], ["20260101143958-7db3"])
        self.assertEqual(os.listdir(roots), ["compute-router-job-20260101053406-b111"])   # the running job's root stays


if __name__ == "__main__":
    unittest.main()
