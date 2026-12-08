"""The sample counts the whole job (tree, group, runner, and processes in the job's folders) once,
and gives the CPU of processes of no job as other_cpu."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

SOURCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "router", "remote", "cr_remote.py")
sys.path.insert(0, os.path.dirname(SOURCE))
spec = importlib.util.spec_from_file_location("cr_remote_members_test", SOURCE)
remote = importlib.util.module_from_spec(spec)
spec.loader.exec_module(remote)

BASE = "/base"


class FakePaths:
    def __init__(self, cwd=None, args=None):
        self.folders, self.texts = cwd or {}, args or {}

    def cwd(self, pid):
        return self.folders.get(pid)

    def args(self, pid):
        return self.texts.get(pid)


def table(rows):
    """pid -> (ppid, pgid, cpus, rss GiB), as ps_table gives."""
    return {pid: (parent, group, cpu, 0.5) for pid, parent, group, cpu in rows}


def job(name, pid, phase="run", start=100.0, wt=None):
    return {"job": name, "pid": pid, "phase": phase, "start": start, "wt_name": wt or ("wt-" + name)}


class Members(unittest.TestCase):
    def test_probe_marks_the_job_stopped_when_all_live_members_are_stopped(self):
        jobs = [job("paused", 20), job("active", 30), job("missing", 40)]
        text = "\n".join(["20 1 20 0.0 2048 Ts", "21 1 20 0.0 2048 T", "22 20 20 0.0 0 Z",
                          "30 1 30 0.0 2048 Ts", "31 30 30 5.0 2048 S"])
        remote.measured_reservations(jobs, text)
        self.assertTrue(jobs[0]["stopped"])
        self.assertFalse(jobs[1]["stopped"])
        self.assertNotIn("stopped", jobs[2])

    def test_tree_group_and_runner(self):
        processes = table([(10, 1, 10, 0.1),     # supervise
                           (11, 10, 11, 0.2),    # runner (cr_remote.py run)
                           (20, 11, 20, 1.0),    # the command (own session)
                           (21, 20, 20, 1.0),    # child
                           (22, 1, 20, 1.0),     # re-parented, same group
                           (23, 21, 23, 1.0)])   # own group, parent alive
        paths = FakePaths(cwd={pid: "/home" for pid in processes},
                          args={11: "/usr/bin/python3\0/base/bin/cr_remote.py\0run\0", 10: "/base/bin/cr_remote.py\0supervise\0"})
        members, heavy = remote.job_members(processes, [job("a", 20)], BASE, paths)
        self.assertEqual(members["a"], {11, 20, 21, 22, 23})
        self.assertEqual(heavy, {10})              # supervise: heavy's process, of no job

    def test_runner_is_counted_only_when_it_is_heavys_runner(self):
        processes = table([(11, 1, 11, 0.2), (20, 11, 20, 1.0)])
        paths = FakePaths(cwd={11: "/home", 20: "/home"}, args={11: "/bin/zsh\0"})
        members, _ = remote.job_members(processes, [job("a", 20)], BASE, paths)
        self.assertEqual(members["a"], {20})

    def test_detached_child_in_the_job_copy_is_counted_with_its_children(self):
        processes = table([(20, 5, 20, 1.0),
                           (30, 1, 30, 2.0),     # a server that left the job: own group, parent launchd
                           (31, 30, 30, 0.5),    # its helper with cwd /
                           (40, 1, 40, 0.7)])    # rsync --server of a copy-in: folder home, path in its arguments
        paths = FakePaths(cwd={20: "/x", 30: "/base/wt/wt-a/app", 31: "/", 40: "/home"},
                          args={40: "rsync\0--server\0.\0/base/wt/wt-a/\0", 31: "helper\0"})
        members, heavy = remote.job_members(processes, [job("a", 20)], BASE, paths)
        self.assertEqual(members["a"], {20, 30, 31, 40})
        self.assertEqual(heavy, set())

    def test_scratch_and_outputs_folders_count(self):
        processes = table([(20, 5, 20, 1.0), (30, 1, 30, 1.0), (31, 1, 31, 1.0)])
        paths = FakePaths(cwd={30: "/var/T/compute-router-job-a/tmp", 31: "/base/jobs/a"})
        members, _ = remote.job_members(processes, [job("a", 20)], BASE, paths)
        self.assertEqual(members["a"], {20, 30, 31})

    def test_a_process_counts_for_one_job_only(self):
        # both jobs use one copy (one worktree): the earlier job takes the process; a tree is never taken twice
        processes = table([(20, 5, 20, 1.0), (21, 20, 21, 1.0), (25, 5, 25, 1.0), (30, 1, 30, 1.0)])
        paths = FakePaths(cwd={21: "/base/wt/shared", 30: "/base/wt/shared"})
        jobs = [job("late", 25, start=200.0, wt="shared"), job("early", 20, start=100.0, wt="shared")]
        members, _ = remote.job_members(processes, jobs, BASE, paths)
        self.assertEqual(members["early"], {20, 21, 30})
        self.assertEqual(members["late"], {25})
        everything = [pid for found in members.values() for pid in found]
        self.assertEqual(len(everything), len(set(everything)))

    def test_a_similar_name_is_not_the_job_copy(self):
        processes = table([(20, 5, 20, 1.0), (30, 1, 30, 1.0), (31, 1, 31, 1.0)])
        paths = FakePaths(cwd={30: "/base/wt/wt-a2", 31: "/elsewhere/base/wt/wt-a"}, args={30: "x\0", 31: "x\0"})
        members, heavy = remote.job_members(processes, [job("a", 20)], BASE, paths)
        self.assertEqual(members["a"], {20})
        self.assertEqual(heavy, {30})               # under heavy's base, of no job

    def test_prepare_phase_has_no_group_and_no_runner(self):
        processes = table([(11, 1, 11, 0.2), (12, 11, 12, 0.3), (13, 1, 11, 0.4)])
        paths = FakePaths(cwd={13: "/home"}, args={13: "x\0"})
        members, _ = remote.job_members(processes, [job("a", 11, phase="prepare")], BASE, paths)
        self.assertEqual(members["a"], {11, 12})

    def test_the_loop_is_never_a_job_process(self):
        processes = table([(1, 0, 1, 0.0), (5, 1, 5, 0.1), (6, 5, 6, 0.1), (7, 6, 7, 0.2), (8, 7, 7, 0.1), (20, 1, 20, 1.0)])
        core, parents = remote.own_processes(processes, me=7)
        self.assertEqual((core, parents), ({7, 8}, {5, 6}))
        paths = FakePaths(cwd={7: "/base/wt/wt-a"})
        members, _ = remote.job_members(processes, [job("a", 20)], BASE, paths, own=core)
        self.assertEqual(members["a"], {20})

    def test_without_path_reader_the_tree_still_counts(self):
        processes = table([(20, 5, 20, 1.0), (21, 20, 21, 1.0)])
        members, heavy = remote.job_members(processes, [job("a", 20)], BASE, None)
        self.assertEqual((members["a"], heavy), ({20, 21}, set()))


class Live(unittest.TestCase):
    """Real processes on this Mac: a detached, re-parented process with its folder in the job copy."""

    def setUp(self):
        self.folder = os.path.realpath(tempfile.mkdtemp(prefix="sample-members-"))
        self.base = os.path.join(self.folder, "base")
        self.copy = os.path.join(self.base, "wt", "wt-live")
        os.makedirs(self.copy)
        os.makedirs(os.path.join(self.base, "running"))
        self.pids = []

    def tearDown(self):
        for pid in self.pids:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        shutil.rmtree(self.folder, ignore_errors=True)

    def orphan(self, cwd):
        """A python process in its own session whose parent has ended (its parent becomes launchd)."""
        out = subprocess.run([sys.executable, "-c", (
            "import os, subprocess, sys\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], cwd=%r, start_new_session=True,"
            " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "print(p.pid)\n") % cwd], capture_output=True, text=True, check=True).stdout
        pid = int(out.strip())
        self.pids.append(pid)
        return pid

    @unittest.skipUnless(sys.platform == "darwin", "macOS only (vm_stat, sysctl, libproc, APFS)")
    def test_reader_gives_the_folder_and_the_arguments(self):
        paths = remote.ProcPaths()
        pid = self.orphan(self.copy)
        end = time.monotonic() + 5
        while True:
            folder, arguments = paths.cwd(pid), paths.args(pid)
            if (folder == self.copy and "time.sleep(60)" in (arguments or "")) or time.monotonic() >= end:
                break
            time.sleep(0.1)                         # the child can still be in its exec
        # Assert the same observation that passed readiness. A second sysctl read
        # can fail transiently after the first successful sample on a busy Mac.
        self.assertEqual(folder, self.copy)
        self.assertIn("time.sleep(60)", arguments or "")
        self.assertIsNone(paths.cwd(1))             # launchd: another user's process

    @unittest.skipUnless(sys.platform == "darwin", "macOS only (vm_stat, sysctl, libproc, APFS)")
    def test_the_job_counts_its_re_parented_child_and_other_cpu_is_in_the_line(self):
        root = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
        self.pids.append(root.pid)
        child = self.orphan(self.copy)
        with open(os.path.join(self.base, "running", "live.json"), "w") as stream:
            json.dump({"job": "live", "pid": root.pid, "phase": "run", "start": time.time(), "wt_name": "wt-live",
                       "class": "compute", "cmd": "sleep"}, stream)
        end = time.time() + 5
        while remote.ProcPaths().cwd(child) != self.copy and time.time() < end:
            time.sleep(0.1)
        table_text = subprocess.run(["/bin/ps", "-A", "-o", "pid=,ppid=,pgid=,%cpu=,rss="], capture_output=True,
                                    text=True, check=True).stdout
        processes = remote.ps_table(table_text)
        self.assertEqual(processes[child][0], 1)    # re-parented: the old tree rule misses it
        self.assertNotIn(child, remote.job_tree(processes, root.pid))
        members, _ = remote.job_members(processes, [{"job": "live", "pid": root.pid, "phase": "run",
                                                     "start": 1.0, "wt_name": "wt-live"}], self.base, remote.ProcPaths())
        self.assertIn(child, members["live"])
        out = subprocess.run([sys.executable, SOURCE, "sample", "--every", "0.5", "--count", "2", "--stdin-timeout", "0",
                              "--base", self.base], capture_output=True, text=True, timeout=30, check=True).stdout
        line = json.loads(out.splitlines()[-1])
        self.assertIsInstance(line["other_cpu"], float)
        self.assertIsInstance(line["heavy_cpu"], float)
        self.assertLessEqual(line["other_cpu"], line["cpu_ps"] + 0.01)
        live = next(job for job in line["jobs"] if job["id"] == "live")
        child_gb = processes[child][3]
        self.assertGreaterEqual(live["mem_gb"] + 0.002, child_gb)   # the child's memory counts for the job


if __name__ == "__main__":
    unittest.main()
