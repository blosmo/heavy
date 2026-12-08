"""Copy-back into the caller's folder: real collect_outputs and real rsync, with a local shell in place of ssh.

Outputs never land through a link, a failed copy-back publishes nothing, a replaced caller entry is kept, and
copy-backs into one folder run one at a time."""
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
import heavy


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as stream:
        stream.write(text)


def read(path):
    with open(path) as stream:
        return stream.read()


def job_id(offset_s=0):
    return time.strftime("%Y%m%d%H%M%S", time.localtime(time.time() + offset_s)) + "-abcd"


class CopyBack(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.home = self.path("home")
        self.root = self.path("caller")
        self.outside = self.path("OUTSIDE")
        self.remote = self.path("remote")
        self.rsh = os.path.join(self.tmp, "rsh")
        with open(self.rsh, "w") as stream:
            stream.write('#!/bin/sh\nshift\nexec /bin/sh -c "$*"\n')
        os.chmod(self.rsh, 0o755)
        for name, value in (("DATA", os.path.join(self.home, "data")), ("REAL_HOME", self.home),
                            ("PRO_BASE", self.remote), ("queue_note", lambda *a, **k: None)):
            patch = mock.patch.object(heavy, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        environment = mock.patch.dict(os.environ, {"TMPDIR": self.path("tmpdir"),
                                                   "HEAVY_OUTPUT_DIR": self.path("heavy-output")})
        environment.start()
        self.addCleanup(environment.stop)

    def path(self, name):
        path = os.path.join(self.tmp, name)
        os.makedirs(path, exist_ok=True)
        return path

    def ssh(self, name="mini", base=None):
        backend = heavy.SSHBackend.__new__(heavy.SSHBackend)
        backend.name, backend.cfg = name, {}
        backend.m = {"ssh_host": "localhost", "base_dir": base or self.remote}
        backend.ssh_base = lambda: [self.rsh]
        return backend

    def pro(self):
        backend = heavy.ProCopyBackend.__new__(heavy.ProCopyBackend)
        backend.name, backend.cfg = "pro", {}
        return backend

    def job_file(self, rel, text):
        write(os.path.join(self.remote, "wt", "copy1", rel), text)

    def collect(self, backend, pulls=(), env_pulls=(), changed=False, job=None):
        heavy.collect_outputs(backend, job or job_id(60), "copy1", self.root, list(pulls), list(env_pulls),
                              changed, False, reconcile=True)
        return backend.copy_result

    def caller_tree(self):
        found = []
        for directory, dirs, files in os.walk(self.root):
            for name in dirs + files:
                found.append(os.path.relpath(os.path.join(directory, name), self.root))
        return sorted(found)

    def test_a_pull_through_a_caller_link_writes_nothing_outside(self):
        self.job_file("out/x", "job output")
        os.symlink(self.outside, os.path.join(self.root, "out"))
        for backend in (self.ssh(), self.pro()):
            result = self.collect(backend, ["out/x"])
            self.assertEqual(os.listdir(self.outside), [])
            self.assertFalse(result["ok"])
            self.assertIn("symbolic link", result["reason"])
            self.assertEqual(self.caller_tree(), ["out"])

    def test_an_env_folder_swapped_for_a_link_during_the_run_gets_nothing(self):
        allowed = os.path.join(os.environ["HEAVY_OUTPUT_DIR"], "results")
        os.makedirs(allowed)
        job = job_id(60)
        _, env_pulls = heavy.translate_env_paths({"RESULTS_DIR": allowed}, self.root, job, {}, note=False)
        self.assertEqual(len(env_pulls), 1)
        os.rename(allowed, allowed + ".old")
        os.symlink(self.outside, allowed)
        write(os.path.join(self.remote, env_pulls[0][0], "junit.xml"), "job env output")
        for backend in (self.ssh(), self.pro()):
            result = self.collect(backend, env_pulls=env_pulls, job=job)
            self.assertEqual(os.listdir(self.outside), [])
            self.assertFalse(result["ok"])
            self.assertIn("symbolic link", result["reason"])

    def env_pulls(self, value, job):
        cwd = os.path.join(self.tmp, "real", "cwd")
        os.makedirs(cwd, exist_ok=True)
        caller = mock.patch.dict(heavy._REF_JOB, {"orig_cwd": cwd})
        caller.start()
        self.addCleanup(caller.stop)
        return heavy.translate_env_paths({"RESULTS_DIR": value}, self.root, job, {}, note=False)[1]

    def test_an_env_folder_reached_through_a_link_above_its_anchor_is_copied_back(self):
        os.symlink("real", os.path.join(self.tmp, "link"))
        value = os.path.join(self.tmp, "link", "cwd", "out")
        job = job_id(60)
        env_pulls = self.env_pulls(value, job)
        self.assertEqual(len(env_pulls), 1)
        write(os.path.join(self.remote, env_pulls[0][0], "junit.xml"), "job env output")
        for backend in (self.ssh(), self.pro()):
            with self.subTest(backend=backend.name):
                result = self.collect(backend, env_pulls=env_pulls, job=job)
                self.assertTrue(result["ok"], result)
                self.assertEqual(read(os.path.join(self.tmp, "real", "cwd", "out", "junit.xml")), "job env output")

    def test_an_env_path_through_a_link_below_its_anchor_is_refused_at_job_start(self):
        cwd = os.path.join(self.tmp, "real", "cwd")
        os.makedirs(os.path.join(cwd, "inside"))
        os.symlink("inside", os.path.join(cwd, "same"))
        os.symlink(self.outside, os.path.join(cwd, "away"))
        for name in ("same", "away"):
            with self.subTest(link=name):
                self.assertEqual(self.env_pulls(os.path.join(cwd, name, "out"), job_id(60)), [])
        self.assertEqual(os.listdir(self.outside), [])

    def test_a_caller_file_where_the_job_made_a_folder_is_kept(self):
        self.job_file("d/x", "job d/x")
        write(os.path.join(self.root, "d"), "caller file d")
        job = job_id(60)
        result = self.collect(self.ssh(), ["d"], job=job)
        self.assertTrue(result["ok"], result)
        self.assertEqual(read(os.path.join(self.root, "d", "x")), "job d/x")
        self.assertEqual(read(os.path.join(self.root, ".heavy-replaced-" + job, "d")), "caller file d")

    def test_a_caller_edit_made_during_the_run_is_kept_and_an_older_file_is_replaced(self):
        self.job_file("a", "job version of a")
        self.job_file("b", "job version of b")
        write(os.path.join(self.root, "a"), "caller edit during the run")
        write(os.path.join(self.root, "b"), "older caller b")
        started_before_the_edit = job_id(-60)
        os.utime(os.path.join(self.root, "b"), (1, 1))
        result = self.collect(self.pro(), ["a"], job=started_before_the_edit)
        self.assertTrue(result["ok"], result)
        self.assertEqual(read(os.path.join(self.root, "a")), "job version of a")
        self.assertEqual(read(os.path.join(self.root, ".heavy-replaced-" + started_before_the_edit, "a")),
                         "caller edit during the run")
        started_after_the_file = job_id(60)
        result = self.collect(self.pro(), ["b"], job=started_after_the_file)
        self.assertTrue(result["ok"], result)
        self.assertEqual(read(os.path.join(self.root, "b")), "job version of b")
        self.assertFalse(os.path.lexists(os.path.join(self.root, ".heavy-replaced-" + started_after_the_file)))

    def test_a_failed_copy_back_publishes_nothing(self):
        self.job_file("report/summary.txt", "NEW summary")
        write(os.path.join(self.root, "report", "summary.txt"), "OLD summary")
        for backend in (self.ssh(), self.pro()):
            result = self.collect(backend, ["report", "coverage"])
            self.assertFalse(result["ok"])
            self.assertEqual(read(os.path.join(self.root, "report", "summary.txt")), "OLD summary")
            self.assertEqual(self.caller_tree(), ["report", "report/summary.txt"])

    def test_copy_backs_into_one_folder_run_one_at_a_time(self):
        self.job_file("p1/out.txt", "from job A")
        self.job_file("p2/out.txt", "from job A")
        other = self.path("remote-b")
        for rel in ("p1/out.txt", "p2/out.txt"):
            write(os.path.join(other, "wt", "copy1", rel), "from job B")
        events, release = [], threading.Event()
        real_pull = heavy.SSHBackend.pull

        def pull(backend, wt_name, rel, root):
            events.append(backend.name + ":" + rel)
            if backend.name == "A" and rel == "p1":
                release.wait(5)
            return real_pull(backend, wt_name, rel, root)

        first, second = self.ssh("A"), self.ssh("B", other)
        threads = [threading.Thread(target=self.collect, args=(backend, ["p1", "p2"])) for backend in (first, second)]
        with mock.patch.object(heavy.SSHBackend, "pull", pull):
            threads[0].start()
            while not events:
                time.sleep(0.01)
            threads[1].start()
            time.sleep(1)
            release.set()
            for thread in threads:
                thread.join(30)
        names = [event.split(":")[0] for event in events]
        self.assertEqual(names, sorted(names), events)
        self.assertEqual(set(names), {"A", "B"})
        self.assertTrue(first.copy_result["ok"] and second.copy_result["ok"])
        self.assertEqual({read(os.path.join(self.root, p, "out.txt")) for p in ("p1", "p2")}, {"from job B"})


if __name__ == "__main__":
    unittest.main()
