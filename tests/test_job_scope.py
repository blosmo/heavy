"""Job end, cancellation, lease loss and reaping end every process of the job.

A child that starts its own session must exit too.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router", "remote"))
import cr_remote


class NodeHeap(unittest.TestCase):
    def test_capped_job_defaults_node_to_three_quarters_of_the_limit(self):
        env = {}
        cr_remote.default_node_heap(env, 4)
        self.assertEqual(env["NODE_OPTIONS"], "--max-old-space-size=3072")

        env["NODE_OPTIONS"] = '--require "./path with spaces.js"'
        cr_remote.default_node_heap(env, 19)
        self.assertEqual(env["NODE_OPTIONS"], '--max-old-space-size=14592 --require "./path with spaces.js"')

    def test_keeps_caller_heap_settings_and_malformed_options(self):
        for options in ("--max-old-space-size=8192 --enable-source-maps",
                        "--max_old_space_size 8192",
                        "--max-old-space-size-percentage=60",
                        '--require "invalid'):
            with self.subTest(options=options):
                env = {"NODE_OPTIONS": options}
                cr_remote.default_node_heap(env, 4)
                self.assertEqual(env["NODE_OPTIONS"], options)


class Kill(unittest.TestCase):
    def test_every_end_path_calls_it_behind_the_switch(self):
        source = open(cr_remote.__file__).read()
        self.assertIn('job_contain(job, wt, contain_roots(), why="job end", recorded=peak.recorded, pgid=p.pid)', source)
        self.assertIn('job_contain(job, wt, contain_roots(), why="lease expired", pgid=p.pid)', source)
        self.assertIn('job_contain(job, wt, contain_roots(), why="client gone or cancelled", pgid=p.pid)', source)
        self.assertIn('out["reaped_job_pids"] = reap_job_pids(live, dry)', source)
        self.assertIn('contain = job_containment_rule(header)["enabled"]', source)
        self.assertIn('if job_containment_rule(req)["enabled"] and req.get("reap_job_scopes", True):', source)


class Ended(unittest.TestCase):
    def test_a_job_is_ended_only_with_its_exit_file_and_no_runner_record(self):
        with tempfile.TemporaryDirectory() as base:
            os.makedirs(os.path.join(base, "results"))
            with mock.patch.object(cr_remote, "BASE", base):
                with mock.patch.object(cr_remote, "running_jobs", lambda prune=True: []):
                    self.assertFalse(cr_remote.job_ended("J9"))
                    open(os.path.join(base, "results", "J9"), "w").write("0")
                    self.assertTrue(cr_remote.job_ended("J9"))
                with mock.patch.object(cr_remote, "running_jobs", lambda prune=True: [{"job": "J9"}]):
                    self.assertFalse(cr_remote.job_ended("J9"))


class Switch(unittest.TestCase):
    def test_off_unless_the_caller_sends_enabled_true(self):
        rule = cr_remote.job_containment_rule
        self.assertFalse(rule()["enabled"])
        self.assertFalse(rule({})["enabled"])
        self.assertFalse(rule({"job_containment": {}})["enabled"])
        self.assertFalse(rule({"job_containment": {"enabled": "yes"}})["enabled"])
        self.assertTrue(rule({"job_containment": {"enabled": True}})["enabled"])



class ProcessRows(unittest.TestCase):
    def test_reads_a_latin1_process_name(self):
        row = b"42 1 42 %d 00:05 caf\xe9\n" % os.getuid()
        run = subprocess.run

        def latin1_ps(_argv, **kwargs):
            return run([sys.executable, "-B", "-c", "import sys; sys.stdout.buffer.write(%r)" % row], **kwargs)

        with mock.patch.object(cr_remote.subprocess, "run", side_effect=latin1_ps):
            self.assertEqual(cr_remote.process_rows(), {42: (1, 42, 5, "caf\ufffd")})


@unittest.skipUnless(sys.platform == "darwin" and cr_remote.PID_RUSAGE is not None, "macOS containment")
class MacContainment(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="contain-fixture-")
        self.base = os.path.join(self.tmp, "base")
        os.makedirs(self.base)
        for patch in (mock.patch.object(cr_remote, "JOB_PIDS_DIR", os.path.join(self.base, "job-pids")),
                      mock.patch.object(cr_remote, "CONTAIN_LOG", os.path.join(self.base, "job-containment.jsonl")),
                      mock.patch.object(cr_remote, "running_jobs", lambda prune=True: []),
                      mock.patch.object(cr_remote, "job_ended", lambda job: True),
                      mock.patch.object(cr_remote, "log", lambda *a: None)):
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def detached(self, cwd):
        """a grandchild in its own session whose parent is gone (the Web fault): sh exits at once."""
        import subprocess
        out = subprocess.run(["/bin/sh", "-c", 'cd "$1" && (sleep 600 </dev/null >/dev/null 2>&1 & echo $!)', "sh", cwd],
                             capture_output=True, text=True, start_new_session=True)
        pid = int(out.stdout.split()[-1])
        self.addCleanup(lambda: os.kill(pid, 9) if cr_remote.pid_alive(pid) else None)
        return pid

    def test_a_detached_process_in_the_job_root_is_ended(self):
        root = os.path.join(self.tmp, "jobroot")
        os.makedirs(root)
        pid = self.detached(root)
        out = cr_remote.job_contain("J1", roots=[root], why="job end")
        self.assertIn(pid, [e["pid"] for e in out["ended"]])
        self.assertFalse(cr_remote.pid_alive(pid))

    def test_recorded_pids_are_ended_only_with_the_same_start_time(self):
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        pid = self.detached(elsewhere)
        identity = cr_remote.process_footprint(pid)[0]
        os.makedirs(cr_remote.JOB_PIDS_DIR)
        with open(cr_remote.job_pids_path("J2"), "w") as stream:
            stream.write("%d %d\n" % (pid, identity[1] + 1))          # the pid was reused: another process
        self.assertEqual(cr_remote.job_contain("J2", why="job end")["ended"], [])
        self.assertTrue(cr_remote.pid_alive(pid))
        with open(cr_remote.job_pids_path("J2"), "w") as stream:
            stream.write("%d %d\n" % identity)
        with mock.patch.object(cr_remote, "job_ended", lambda job: False):     # not ended: never reaped
            self.assertEqual(cr_remote.reap_job_pids(set(), dry=True), [])
        self.assertEqual(cr_remote.reap_job_pids({"OTHER"}, dry=True), [{"job": "J2", "ended": 1, "dry": True}])
        self.assertTrue(cr_remote.pid_alive(pid))                     # dry ends nothing
        self.assertEqual(cr_remote.reap_job_pids({"J2"}), [])         # a live job is left alone
        self.assertTrue(cr_remote.pid_alive(pid))
        self.assertEqual(cr_remote.reap_job_pids(set()), [{"job": "J2", "ended": 1, "dry": False}])
        self.assertFalse(cr_remote.pid_alive(pid))
        self.assertFalse(os.path.exists(cr_remote.job_pids_path("J2")))

    def test_a_tree_that_respawns_itself_when_its_parent_dies_is_ended(self):
        """A child forks a new copy of itself each time, and the parent exits (parent 1, same group)."""
        import subprocess
        root = os.path.join(self.tmp, "jobroot")
        os.makedirs(root)
        log = os.path.join(self.tmp, "pids")
        code = ("import os,sys,time\n"
                "log=sys.argv[1]\n"
                "while True:\n"
                "    pid=os.fork()\n"
                "    if pid: os._exit(0)\n"
                "    open(log,'a').write('%d\\n'%os.getpid())\n"
                "    time.sleep(0.2)\n")
        first = subprocess.Popen([sys.executable, "-c", code, log], cwd=root, start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
        first.wait(timeout=5)                         # the job's own process has ended; its group lives on
        out = cr_remote.job_contain("J4", roots=[root], why="job end", pgid=first.pid)
        self.assertTrue(out["ended"])
        time.sleep(1.0)
        with open(log) as stream:
            pids = [int(x) for x in stream.read().split()]
        self.assertGreater(len(pids), 2)
        alive = [pid for pid in pids if cr_remote.pid_alive(pid)]
        for pid in alive:
            os.kill(pid, 9)
        self.assertEqual(alive, [])

    def test_the_whole_process_group_ends_with_the_job(self):
        import subprocess
        leader = subprocess.Popen(["/bin/sh", "-c", "sleep 600 & sleep 600 & wait"], start_new_session=True,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: leader.poll() is None and leader.kill())
        time.sleep(0.5)
        out = cr_remote.job_contain("J5", why="job end", pgid=leader.pid)
        self.assertGreaterEqual(len(out["ended"]), 3)
        leader.wait(timeout=5)
        self.assertNotEqual(leader.returncode, 0)

    def test_the_sampler_records_members_with_their_start_time(self):
        import subprocess
        child = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        self.addCleanup(child.kill)
        peak = cr_remote.JobPeaks(child.pid)
        peak.pids_file = os.path.join(self.base, "job-pids", "J3")
        peak.sample()
        self.assertIn(cr_remote.process_footprint(child.pid)[0], cr_remote.read_job_pids(path=peak.pids_file))


if __name__ == "__main__":
    unittest.main()
