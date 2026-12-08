"""linux1 job roots on the router's own tmpfs.

Small-file writes on the NVMe ext4 job root were slow (a App storage case 19.8 s against 2.2 s on tmpfs). A Linux
host with <base>/job-root-base naming a mounted tmpfs puts the job roots there; else /var/tmp as before. heavy refuses
the host while that tmpfs is low on space or inodes (an inode fault), and adds the temp share to the memory ask."""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
sys.path.insert(0, os.path.join(ROOT, "router", "remote"))
import cr_remote
import heavy
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


class RootBase(unittest.TestCase):
    def setUp(self):
        self.saved = (cr_remote.LINUX, cr_remote.JOB_ROOT_CONF, cr_remote.tmpfs_mount, os.environ.pop("CR_JOB_ROOT_BASE", None))
        self.tmp = tempfile.TemporaryDirectory()
        cr_remote.LINUX = True
        cr_remote.JOB_ROOT_CONF = os.path.join(self.tmp.name, "job-root-base")

    def tearDown(self):
        cr_remote.LINUX, cr_remote.JOB_ROOT_CONF, cr_remote.tmpfs_mount, env = self.saved
        if env is not None:
            os.environ["CR_JOB_ROOT_BASE"] = env
        self.tmp.cleanup()

    def test_the_conf_file_names_a_mounted_tmpfs(self):
        mount = os.path.join(self.tmp.name, "crj")
        os.makedirs(mount)
        with open(cr_remote.JOB_ROOT_CONF, "w") as stream:
            stream.write(mount + "\n")
        cr_remote.tmpfs_mount = lambda path: path == mount
        with mock.patch.object(cr_remote, "JOB_TMPDIR_MAX", 4096):      # the length rule: test_job_tmp_disk
            self.assertEqual(cr_remote.configured_job_root_base(), mount)
        cr_remote.tmpfs_mount = lambda path: False                  # not mounted (after a reboot): the disk as before
        self.assertEqual(cr_remote.configured_job_root_base(), "/var/tmp")

    def test_no_conf_file_keeps_var_tmp_and_old_roots_are_still_cleaned(self):
        self.assertEqual(cr_remote.configured_job_root_base(), "/var/tmp")
        self.assertIn("/var/tmp/compute-router-job-j1", cr_remote.job_roots("j1"))


class Admission(unittest.TestCase):
    def cfg(self):
        return {"machines": {T("{linux1}"): {"mem_gb": 30, "job_tmpfs": {"min_free_gb": 3, "min_inode_free_pct": 20, "ask_gb": 1.0}}}}

    def test_low_space_or_inodes_on_the_job_tmpfs_refuse(self):
        root = {"path": "/var/tmp/crj", "tmpfs": True, "free_gb": 10.0, "inode_free_pct": 80.0}
        self.assertIsNone(heavy.job_root_block(T("{linux1}"), {"job_root": root}, self.cfg()))
        self.assertIn("free 2.0 GB < 3 GB", heavy.job_root_block(T("{linux1}"), {"job_root": dict(root, free_gb=2.0)}, self.cfg()))
        self.assertIn("free inodes 10% < 20%", heavy.job_root_block(T("{linux1}"), {"job_root": dict(root, inode_free_pct=10.0)}, self.cfg()))
        self.assertIn("no space or inode reading", heavy.job_root_block(T("{linux1}"), {"job_root": dict(root, free_gb=None)}, self.cfg()))
        self.assertIsNone(heavy.job_root_block(T("{linux1}"), {"job_root": dict(root, tmpfs=False, free_gb=0.1)}, self.cfg()))
        self.assertIsNone(heavy.job_root_block(T("{mini3}"), {}, self.cfg()))


if __name__ == "__main__":
    unittest.main()
