"""The root helper (router/remote/heavy_root_helper.py) and the runner's use of it.

These tests run unprivileged: they check argument validation and the fd-based removal in a temporary tree, with
symlink swaps.
"""
import ast
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
sys.path.insert(0, os.path.join(ROOT, "router", "remote"))
import cr_remote  # noqa: E402

HELPER_FILE = os.path.join(ROOT, "router", "remote", "heavy_root_helper.py")
spec = importlib.util.spec_from_file_location("heavy_root_helper", HELPER_FILE)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)

UID = os.getuid()
LINUX = sys.platform.startswith("linux")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="root-helper-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "base")
        self.outside = os.path.join(self.tmp, "outside")
        for folder in ("trash", "tmp", "wt", "ovl", "trees/k", self.outside):
            os.makedirs(os.path.join(self.root, folder))
        with open(os.path.join(self.outside, "keep"), "w") as stream:
            stream.write("keep")
        self.config = {"job_roots": [self.root], "ci_slice": "user-1000.slice", "copy_scope_uids": []}

    def rm(self, path):
        return helper.do_rm(path, self.config, UID)


class Config(Base):
    def test_config_is_checked(self):
        path = os.path.join(self.tmp, "conf", "root-helper.json")
        os.makedirs(os.path.dirname(path), mode=0o755)
        os.chmod(os.path.dirname(path), 0o755)
        with open(path, "w") as stream:
            json.dump({"job_roots": [self.root], "ci_slice": "user-1000.slice", "copy_scope_uids": [1001]}, stream)
        os.chmod(path, 0o644)
        self.assertEqual(helper.load_config(path, trusted_uid=UID)["copy_scope_uids"], [1001])
        os.chmod(path, 0o664)
        with self.assertRaises(helper.Refused):
            helper.load_config(path, trusted_uid=UID)
        os.chmod(path, 0o644)
        os.chmod(os.path.dirname(path), 0o777)
        with self.assertRaises(helper.Refused):
            helper.load_config(path, trusted_uid=UID)
        os.chmod(os.path.dirname(path), 0o755)
        with self.assertRaises(helper.Refused):          # not owned by the trusted user
            helper.load_config(path, trusted_uid=UID + 1)

    def test_bad_config_values(self):
        for bad in ({}, {"job_roots": []}, {"job_roots": ["rel/x"]}, {"job_roots": ["/a/../b"]},
                    {"job_roots": ["/a"], "ci_slice": "x; rm"},
                    {"job_roots": ["/a"], "copy_scope_uids": [0]}, {"job_roots": ["/a"], "copy_scope_uids": ["1"]}):
            with self.assertRaises(helper.Refused, msg=bad):
                helper.parse_config(bad)

    def test_installed_config_keeps_working_without_the_mount_key(self):
        config = helper.parse_config(dict(self.config, cheap_worktree_root="/srv/ci-cow/trees"))
        self.assertEqual(config, self.config)

    def test_needs_sudo_uid(self):
        for env in ({}, {"SUDO_UID": "0"}, {"SUDO_UID": "x"}, {"SUDO_UID": "-1"}):
            with self.assertRaises(helper.Refused):
                helper.caller_uid(env)
        self.assertEqual(helper.caller_uid({"SUDO_UID": "1000"}), 1000)

    def test_usage(self):
        env = {"SUDO_UID": str(UID)}
        for argv in ([], ["rm"], ["rm", "a", "b"], ["umount", "-f", "x"], ["mount", "a"], ["chown", "x"],
                     ["mount", self.root + "/trees/k", self.root + "/ovl/ovl-J/upper", self.root + "/ovl/ovl-J/work",
                      self.root + "/wt/ovl-J"], ["umount", self.root + "/wt/ovl-J"],
                     ["umount", "-l", self.root + "/wt/ovl-J"]):
            with self.assertRaises(helper.Refused, msg=argv):
                helper.run(argv, config_loader=lambda: self.config, environ=env)

    def test_python39_syntax_and_isolated_shebang(self):
        with open(HELPER_FILE) as stream:
            text = stream.read()
        ast.parse(text, feature_version=(3, 9))
        self.assertTrue(text.startswith("#!/usr/bin/python3 -I\n"))
        self.assertNotIn("import cr_remote", text)


class Paths(Base):
    def test_paths_must_be_plain_and_in_a_job_root(self):
        for bad in ("/etc", self.root, self.root + "/../outside", self.root + "/trash/./x", self.root + "/trash//x",
                    self.root + "/trash/x/", "relative/x", self.root + "/trash/a\nb"):
            with self.assertRaises(helper.Refused, msg=bad):
                helper.split_path(bad, [self.root])
        self.assertEqual(helper.split_path(self.root + "/trash/x", [self.root]), (self.root, ["trash", "x"]))

    def test_rm_shapes(self):
        for good in (["trash", "x"], ["tmp", "trash-x"], ["wt", "ovl-J"], ["ovl", "ovl-J"]):
            self.assertTrue(helper.rm_shape(good), good)
        for bad in (["trash"], ["tmp", "x"], ["wt", "app-1"], ["trees", "k"], ["trash", "x", "y"], ["nmcache", "h"]):
            self.assertFalse(helper.rm_shape(bad), bad)

    def test_job_root_owner(self):
        with self.assertRaises(helper.Refused):
            helper.open_root(self.root, UID + 1)
        os.close(helper.open_root(self.root, UID))

    def test_job_root_with_a_symlink_is_refused(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.root, link)
        with self.assertRaises(OSError):
            helper.open_root(link, UID)


class Remove(Base):
    def tree(self, top):
        os.makedirs(os.path.join(top, "a", "b", "c"))
        for name in ("a/f", "a/b/g", "a/b/c/h"):
            with open(os.path.join(top, name), "w") as stream:
                stream.write("x")
        os.symlink(self.outside, os.path.join(top, "a", "to-outside"))
        os.symlink(os.path.join(self.outside, "keep"), os.path.join(top, "a", "b", "to-keep"))
        return top

    def assert_outside_kept(self):
        self.assertEqual(os.listdir(self.outside), ["keep"])
        with open(os.path.join(self.outside, "keep")) as stream:
            self.assertEqual(stream.read(), "keep")

    def test_removes_a_tree_without_following_links(self):
        for path in (self.root + "/trash/x", self.root + "/tmp/trash-y", self.root + "/wt/ovl-J", self.root + "/ovl/ovl-J"):
            self.tree(path)
            self.assertEqual(self.rm(path), 0)
            self.assertFalse(os.path.lexists(path))
        self.assert_outside_kept()

    def test_missing_target_is_done(self):
        self.assertEqual(self.rm(self.root + "/trash/none"), 0)

    def test_link_as_target_or_in_the_path_is_refused(self):
        os.symlink(self.outside, self.root + "/trash/evil")
        with self.assertRaises(OSError):
            self.rm(self.root + "/trash/evil")
        self.assertTrue(os.path.islink(self.root + "/trash/evil"))
        os.rmdir(self.root + "/tmp")
        os.symlink(self.outside, self.root + "/tmp")
        os.makedirs(self.outside + "/trash-z")
        with self.assertRaises(OSError):
            self.rm(self.root + "/tmp/trash-z")
        self.assertTrue(os.path.isdir(self.outside + "/trash-z"))

    def test_folder_swapped_for_a_link_during_the_walk(self):
        top = self.tree(self.root + "/trash/swap")
        real_open = helper.open_child
        swapped = []

        def open_child(dirfd, name, no_xdev):
            if name == "b" and not swapped:          # replace a/b with a link to outside after its lstat
                os.rename(os.path.join(top, "a", "b"), os.path.join(self.tmp, "moved-b"))
                os.symlink(self.outside, os.path.join(top, "a", "b"))
                swapped.append(name)
            return real_open(dirfd, name, no_xdev)
        with mock.patch.object(helper, "open_child", open_child):
            self.assertEqual(self.rm(top), 0)
        self.assertTrue(swapped)
        self.assertFalse(os.path.lexists(top))
        self.assert_outside_kept()

    def test_target_swapped_for_a_link_after_validation(self):
        top = self.tree(self.root + "/trash/late")
        real_parts = helper.open_parts

        def open_parts(rootfd, parts, no_xdev):
            fd = real_parts(rootfd, parts, no_xdev)
            os.rename(top, os.path.join(self.tmp, "moved"))
            os.symlink(self.outside, top)
            return fd
        with mock.patch.object(helper, "open_parts", open_parts):
            with self.assertRaises(OSError):
                self.rm(top)
        self.assert_outside_kept()

    def test_mount_point_inside_is_refused(self):
        top = self.tree(self.root + "/trash/m")
        real_stat = os.stat

        def fake_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if path == "c":
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev + 1) + tuple(st)[3:])
            return st
        with mock.patch.object(helper.os, "stat", fake_stat):
            with self.assertRaises(OSError):
                self.rm(top)
        self.assertTrue(os.path.isdir(os.path.join(top, "a", "b", "c")))

    def test_shape_is_checked_before_anything(self):
        os.makedirs(self.root + "/trees/k/sha")
        with self.assertRaises(helper.Refused):
            self.rm(self.root + "/trees/k")
        self.assertTrue(os.path.isdir(self.root + "/trees/k/sha"))


class PriorityAndScope(Base):
    def test_renice_only_own_processes_and_a_range(self):
        child = subprocess.Popen(["sleep", "30"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        for bad in ("-1", "21", "x", "", "05x"):
            with self.assertRaises(helper.Refused):
                helper.do_renice(bad, str(child.pid), UID)
        for bad_pid in ("0", "-1", "x"):
            with self.assertRaises(helper.Refused):
                helper.do_renice("5", bad_pid, UID)
        if UID != 0:
            with self.assertRaises(helper.Refused):
                helper.do_renice("5", "1", UID)          # pid 1 is root's
        with self.assertRaises(helper.Refused):
            helper.do_renice("19", str(child.pid), UID + 1)
        self.assertEqual(helper.do_renice("19", str(child.pid), UID), 0)
        self.assertEqual(os.getpriority(os.PRIO_PROCESS, child.pid), 19)

    @unittest.skipUnless(LINUX, "Linux only")
    def test_copy_scope_checks_the_process_and_uses_the_configured_slice(self):
        calls = []
        with mock.patch.object(helper.subprocess, "run",
                               lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0)):
            if UID != 0:
                with self.assertRaises(helper.Refused):
                    helper.do_copy_scope("1", self.config, UID)
            with self.assertRaises(helper.Refused):
                helper.do_copy_scope(str(os.getpid()), self.config, UID + 1)
            self.assertEqual(helper.do_copy_scope(str(os.getpid()), dict(self.config, copy_scope_uids=[UID]), UID + 1), 0)
            with self.assertRaises(helper.Refused):
                helper.do_copy_scope(str(os.getpid()), dict(self.config, ci_slice=None), UID)
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertEqual(argv[:2], ["/usr/bin/busctl", "call"])
        self.assertEqual(argv[argv.index("Slice") + 2], "user-1000.slice")
        self.assertIn("cr-copyin-%d.scope" % os.getpid(), argv)


class Runner(unittest.TestCase):
    def test_lowerdir_plus_and_classic_mountinfo(self):
        info = [("/b/wt/ovl-J", "overlay", "rw,lowerdir+=/b/trees/k/aa,upperdir=/b/ovl/ovl-J/upper,workdir=/w"),
                ("/b/wt/ovl-K", "overlay", "rw,lowerdir=/b/nmcache/h1/node_modules:/b/x,upperdir=/u,workdir=/w")]
        with mock.patch.object(cr_remote, "mountinfo", lambda: info), \
                mock.patch.object(cr_remote.os.path, "realpath", lambda p: p):
            self.assertTrue(cr_remote.lower_in_use("/b/trees/k/aa"))
            self.assertTrue(cr_remote.lower_in_use("/b/trees/k"))
            self.assertTrue(cr_remote.lower_in_use("/b/nmcache/h1"))
            self.assertFalse(cr_remote.lower_in_use("/b/trees/k/bb"))

    def test_missing_helper_fails_closed(self):
        with mock.patch.object(cr_remote, "ROOT_HELPER", "/nonexistent/root-helper"), \
                mock.patch.object(cr_remote.subprocess, "run", side_effect=AssertionError("no sudo")), \
                mock.patch.object(cr_remote, "log") as log:
            result = cr_remote.root_helper(["rm", "/x/trash/y"])
        self.assertEqual(result.returncode, 127)
        self.assertIn("not installed", log.call_args[0][0])

    def test_helper_must_be_root_owned(self):
        path = tempfile.mktemp()
        with open(path, "w") as stream:
            stream.write("#!/bin/sh\n")
        self.addCleanup(os.unlink, path)
        os.chmod(path, 0o755)
        self.assertEqual(cr_remote.root_helper_ready(path), UID == 0)
        self.assertFalse(cr_remote.root_helper_ready("/nonexistent"))

    def test_runner_calls_the_helper_not_raw_sudo(self):
        text = open(os.path.join(ROOT, "router", "remote", "cr_remote.py")).read()
        for raw in ('"/bin/rm", "-rf", "--one-file-system"',):
            self.assertNotIn(raw, text)
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        calls = []
        ok = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(cr_remote, "BASE", base), \
                mock.patch.object(cr_remote, "root_helper", lambda args, timeout=120: calls.append(args) or ok):
            trash = os.path.join(base, "trash", "x")
            os.makedirs(trash)
            with mock.patch.object(cr_remote.shutil, "rmtree", side_effect=PermissionError), \
                    mock.patch.object(cr_remote, "LINUX", True), mock.patch.object(cr_remote, "contains_mount", lambda p: False):
                cr_remote.remove_runner_directory(trash)
        real = os.path.realpath(base)
        self.assertEqual(calls, [["rm", real + "/trash/x"]])

    def test_priority_restore_uses_the_helper_when_installed(self):
        with mock.patch.object(cr_remote, "root_helper_ready", lambda path=None: True):
            self.assertEqual(cr_remote.restore_priority_argv(0, 42),
                             ["/usr/bin/sudo", "-n", cr_remote.ROOT_HELPER, "renice", "0", "42"])
        with mock.patch.object(cr_remote, "root_helper_ready", lambda path=None: False):
            self.assertEqual(cr_remote.restore_priority_argv(0, 42),
                             ["/usr/bin/sudo", "-n", "/usr/bin/renice", "0", "-p", "42"])

    def test_job_roots_are_private(self):
        base, roots = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        self.addCleanup(shutil.rmtree, roots, True)
        os.makedirs(os.path.join(base, "owners"))
        os.makedirs(os.path.join(base, "jobs"))
        job = "20260101191350-d212"
        old = os.umask(0o002)
        try:
            with mock.patch.object(cr_remote, "BASE", base), mock.patch.object(cr_remote, "JOB_ROOT_BASE", roots), \
                    mock.patch.object(cr_remote, "storage_path", lambda j: os.path.join(base, "owners", j + ".json")):
                record = cr_remote._begin_storage_locked({"job_id": job, "wt_name": "w"})
                cr_remote.retire_short_tmp(record)
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(record["root"]).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(record["root"], "tmp")).st_mode), 0o700)

    def test_reaper_skips_a_job_root_of_another_user(self):
        base, router = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        self.addCleanup(shutil.rmtree, router, True)
        root = os.path.join(base, "compute-router-job-20260101132858-eafa")
        os.makedirs(os.path.join(root, "tmp"))
        old = time.time() - 7200
        for path in (os.path.join(root, "tmp"), root):
            os.utime(path, (old, old))
        with mock.patch.object(cr_remote, "BASE", router), mock.patch.object(cr_remote.os, "getuid", lambda: UID + 1):
            self.assertEqual(cr_remote.reap_job_roots(set(), bases={base}, cwds=[]), [])
        self.assertTrue(os.path.isdir(root))
        os.makedirs(os.path.join(router, "owners"))
        with open(os.path.join(router, "owners", "20260101132858-eafa.json"), "w") as stream:
            json.dump({"job": "20260101132858-eafa", "state": "finished"}, stream)
        with mock.patch.object(cr_remote, "BASE", router):
            self.assertEqual(len(cr_remote.reap_job_roots(set(), bases={base}, cwds=[])), 1)
        self.assertFalse(os.path.exists(root))


class Install(unittest.TestCase):
    def test_staged_install(self):
        dest = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, dest, True)
        script = os.path.join(ROOT, "router", "remote", "install-root-helper.sh")
        result = subprocess.run(["/bin/sh", script, "--user", "ci", "--job-root", "/srv/ci-base", "--ci-slice",
                                 "user-1000.slice", "--copy-scope-uid", "1001", "--destdir", dest],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(dest + "/etc/sudoers.d/heavy-root-helper") as stream:
            self.assertEqual(stream.read(), "ci ALL=(root) NOPASSWD: /usr/local/libexec/heavy/root-helper\n")
        with open(dest + "/etc/heavy/root-helper.json") as stream:
            self.assertEqual(json.load(stream), {"job_roots": ["/srv/ci-base"], "ci_slice": "user-1000.slice",
                                                 "copy_scope_uids": [1001]})
        with open(dest + "/usr/local/libexec/heavy/root-helper") as stream, open(HELPER_FILE) as source:
            self.assertEqual(stream.read(), source.read())
        self.assertEqual(stat.S_IMODE(os.stat(dest + "/usr/local/libexec/heavy/root-helper").st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(dest + "/etc/sudoers.d/heavy-root-helper").st_mode), 0o440)
        bad = subprocess.run(["/bin/sh", script, "--user", "ci;x", "--job-root", "/srv", "--destdir", dest],
                             capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)

    def test_installer_refuses_unsafe_roots_before_staging(self):
        script = os.path.join(ROOT, "router", "remote", "install-root-helper.sh")
        with tempfile.TemporaryDirectory() as dest:
            for char in ("\t", "\n", "\x1f", "\x7f"):
                with self.subTest(char=char):
                    result = subprocess.run(
                        ["/bin/sh", script, "--user", "ci", "--job-root", "/srv/ci-base",
                         "--job-root", "/srv/bad" + char + "root", "--destdir", dest],
                        capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("install-root-helper:", result.stderr)
                    self.assertEqual(os.listdir(dest), [])


if __name__ == "__main__":
    unittest.main()
