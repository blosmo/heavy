"""on mini2 four process groups of ENDED App jobs (`node --test ... git.check.mjs`
plus two detached `fixtures/git/server.mjs`, ppid 1, 6-8 h old) kept the shared --ref copies example-app-a1b2c3d4e5 and
example-app-b2c3d4e5f6 "busy": jobs waited 10-15 min at "copy busy", and the cleanup reaper never ended them (a copy with any
process in it was added to `busy` before reap_orphans ran). Old code: acquire_copy_lock waited without end, nothing
ended the holders, and two shadow-mode waiters each counted the other's open lock file as use of the copy.
Now: under the copy's flock the holders of ended jobs are ended, the wait has a bound (exit 75 HEAVY_COPY_BUSY), the
reservation sends a still-busy copy to a sibling, and the cleanup reaper ends them with a non-blocking flock."""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router", "remote"))
import copy_stage
import cr_remote as r

def read(path):
    with open(path) as stream:
        return stream.read()


LINUX_TOOLS = os.path.exists(r.LSOF) and os.path.exists("/usr/bin/pgrep")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = self.tmp.name
        self.wt = os.path.join(self.base, "wt", "example-app-a1b2c3d4e5")
        os.makedirs(os.path.join(self.wt, ".heavy"))
        os.makedirs(os.path.join(self.base, "owners"))
        with open(os.path.join(self.wt, ".heavy", "source"), "w") as stream:
            stream.write("/src/example-app")
        self.lock_path = os.path.join(self.wt, ".heavy", "lock")
        open(self.lock_path, "a").close()                # a copy that runners used before
        for patch in (mock.patch.object(r, "BASE", self.base),
                      mock.patch.object(r, "COPY_BUSY_LOG", os.path.join(self.base, "copy-busy.jsonl")),
                      mock.patch.object(r, "running_jobs", lambda prune=True: []),
                      mock.patch.object(r, "log", lambda *a: None),
                      mock.patch.object(r, "LSOF_CACHE_S", 0.0)):      # each check scans (the real-orphan sequences)
            patch.start()
            self.addCleanup(patch.stop)

    def rule(self, **over):
        return dict(r.copy_busy_rule({"copy_busy": {"enabled": True}}), **over)

    def logged(self):
        with open(r.COPY_BUSY_LOG) as stream:
            return [json.loads(line) for line in stream]


class Rule(unittest.TestCase):
    def test_defaults_override_and_off(self):
        self.assertEqual(r.copy_busy_rule(), dict(r.COPY_BUSY_DEFAULTS, enabled=False))   # off unless sent
        self.assertFalse(r.copy_busy_rule({"copy_busy": {}})["enabled"])
        self.assertTrue(r.copy_busy_rule({"copy_busy": {"enabled": True}})["enabled"])
        rule = r.copy_busy_rule({"copy_busy": {"max_wait_s": 60, "min_age_s": "x", "end_stale_after_s": -1}})
        self.assertEqual((rule["max_wait_s"], rule["min_age_s"], rule["end_stale_after_s"]), (60.0, 5.0, 10.0))
        self.assertFalse(r.copy_busy_rule({"copy_busy": {"enabled": False}})["enabled"])
        self.assertEqual(r.COPY_BUSY_EXIT, 75)

    def test_live_config_carries_the_rule_and_heavy_sends_it(self):
        with open(os.path.join(ROOT, "config", "routing.json")) as stream:
            cfg = json.load(stream)
        self.assertEqual(r.copy_busy_rule(cfg)["max_wait_s"], 180.0)
        heavy, cleanup = (read(os.path.join(ROOT, "router", name)) for name in ("heavy.py", "cleanup.py"))
        self.assertIn('copy_busy=cfg.get("copy_busy"))', heavy)
        self.assertIn('"copy_busy": cfg.get("copy_busy"),', heavy)
        self.assertIn('"copy_busy": cfg.get("copy_busy"),', cleanup)


class Sorting(Fixture):
    def test_only_processes_of_ended_jobs_are_stale(self):
        me = os.getpid()
        holders = {11: [self.lock_path], 12: [self.wt + "/a"], 13: [self.wt + "/b"], 14: [self.wt + "/c"],
                   15: [self.wt + "/d"], 16: ["<argv>"], 17: [self.wt + "/e"], me: [self.wt]}
        rows = {me: (1, me, 50, "python3 test"), 11: (1, 11, 900, "python3 cr_remote.py run"),
                12: (1, 12, 900, "/usr/bin/python3 /x/bin/cr_remote.py run"), 13: (1, 13, 900, "/usr/bin/rsync --server"),
                14: (1, 77, 900, "node --test git.check.mjs"), 15: (1, 15, 2, "node server.mjs"),
                16: (1, 16, 25000, "node fixtures/git/server.mjs"), 17: (1, 17, 22000, "node --test x")}
        with mock.patch.object(r, "running_jobs", lambda prune=True: [{"job": "J", "pid": 77, "phase": "run"}]):
            out = r.stale_copy_holders(self.wt, self.rule(), holders, rows)
        self.assertEqual(out["waiters"], [11])
        self.assertEqual(sorted(out["stale"]), [16, 17])
        self.assertEqual(out["kept"], {12: "runner", 13: "sync", 14: "running job group", 15: "younger than 5 s"})

    def test_a_copy_reserved_by_another_job_is_left_alone(self):
        with open(os.path.join(self.base, "owners", "B.json"), "w") as stream:
            json.dump({"job": "B", "wt_name": os.path.basename(self.wt), "state": "reserved"}, stream)
        with open(os.path.join(self.base, "owners", "A.json"), "w") as stream:
            json.dump({"job": "A", "wt_name": os.path.basename(self.wt), "state": "reserved"}, stream)
        out = r.stale_copy_holders(self.wt, self.rule(), {16: [self.wt]}, {16: (1, 16, 9000, "node server.mjs")}, job="A")
        self.assertEqual(out["stale"], {})
        self.assertIn("reserved by job B", out["kept"][16])
        # a running record is not a reservation: under the flock that job only waits
        with open(os.path.join(self.base, "owners", "B.json"), "w") as stream:
            json.dump({"job": "B", "wt_name": os.path.basename(self.wt), "state": "running", "runner_pid": 1}, stream)
        out = r.stale_copy_holders(self.wt, self.rule(), {16: [self.wt]}, {16: (1, 16, 9000, "node server.mjs")}, job="A")
        self.assertEqual(list(out["stale"]), [16])

    def test_a_failed_scan_ends_nothing(self):
        with mock.patch.object(r, "copy_holders", return_value=None):
            self.assertIsNone(r.stale_copy_holders(self.wt))
            self.assertEqual(r.end_stale_copy_holders(self.wt), [])


@unittest.skipUnless(LINUX_TOOLS, "needs lsof and pgrep")
class RealOrphan(Fixture):
    """The mini2 shape: a detached server (own session, parent gone) with its cwd in the copy."""

    def orphan(self):
        # macOS has no setsid(1): a Python child calls setsid() itself; the shell exits, so its parent is gone
        detached = "'%s' -c 'import os, time; os.setsid(); time.sleep(600)' >/dev/null 2>&1 </dev/null & echo $!" % sys.executable
        out = subprocess.run(["/bin/sh", "-c", detached], cwd=self.wt, capture_output=True, text=True, check=True)
        pid = int(out.stdout.split()[-1])
        self.addCleanup(lambda: subprocess.run(["/bin/kill", "-9", str(pid)], capture_output=True))
        deadline = time.time() + 5
        while time.time() < deadline and not r.copy_has_process(self.wt):
            time.sleep(0.1)
        return pid

    def test_the_waiter_ends_the_orphan_and_gets_the_copy(self):
        pid = self.orphan()
        self.assertTrue(r.copy_has_process(self.wt))
        t0 = time.time()
        lock = r.acquire_copy_lock(self.wt, rule=self.rule(end_stale_after_s=0, min_age_s=0, max_wait_s=30), job="NEW")
        lock.close()
        self.assertLess(time.time() - t0, 20)
        self.assertFalse(r.pid_alive(pid))
        row = self.logged()[0]
        self.assertEqual((row["where"], row["job"], row["copy"], row["left"]), ("copy busy", "NEW", "example-app-a1b2c3d4e5", []))
        self.assertEqual([e["pid"] for e in row["ended"]], [pid])

    def test_the_reaper_ends_it_only_while_no_runner_holds_the_copy(self):
        pid = self.orphan()
        rule = self.rule(min_age_s=0)
        with open(self.lock_path, "a") as runner:
            fcntl.flock(runner, fcntl.LOCK_EX)          # a runner prepares or runs a job in the copy
            self.assertEqual(r.reap_copy_holders(self.wt, rule), [])
            self.assertTrue(r.pid_alive(pid))
        self.assertEqual([e["pid"] for e in r.reap_copy_holders(self.wt, rule, dry=True)], [pid])
        self.assertTrue(r.pid_alive(pid))
        self.assertEqual([e["pid"] for e in r.reap_copy_holders(self.wt, rule)], [pid])
        deadline = time.time() + 5
        while time.time() < deadline and r.pid_alive(pid):
            time.sleep(0.1)
        self.assertFalse(r.pid_alive(pid))

    def test_reservation_ends_the_orphan_and_keeps_the_copy(self):
        pid = self.orphan()
        self.assertIsNone(r.reserve_copy_holders(self.wt, self.rule(min_age_s=0), "NEW"))
        self.assertFalse(r.pid_alive(pid))

    def test_reservation_writes_nothing_into_a_copy_without_a_lock_file(self):
        pid = self.orphan()
        os.unlink(self.lock_path)
        self.assertIsNone(r.reserve_copy_holders(self.wt, self.rule(min_age_s=0), "NEW"))
        self.assertFalse(os.path.exists(self.lock_path))
        self.assertTrue(r.pid_alive(pid))

    def test_reservation_sends_a_copy_it_cannot_free_to_a_sibling(self):
        self.orphan()
        reason = r.reserve_copy_holders(self.wt, self.rule(min_age_s=3600), "NEW")   # too young to end
        self.assertIn("a process still uses the copy", reason)
        with open(self.lock_path, "a") as runner:
            fcntl.flock(runner, fcntl.LOCK_EX)
            self.assertIsNone(r.reserve_copy_holders(self.wt, self.rule(min_age_s=0), "NEW"))   # old behaviour


class Bound(Fixture):
    def test_a_copy_that_stays_busy_ends_the_wait(self):
        with mock.patch.object(r, "process_copy_paths", return_value=[self.wt + "/x"]), \
                mock.patch.object(r, "copy_has_process", side_effect=lambda wt, paths=None: bool(paths)), \
                mock.patch.object(r, "end_stale_copy_holders", return_value=[]) as ended, \
                mock.patch.object(r, "stale_copy_holders", return_value={"stale": {}, "waiters": [], "kept": {5: "runner"}}), \
                mock.patch.object(r.time, "sleep", lambda s: None):
            t = [1000.0]
            def clock():
                t[0] += 1
                return t[0]
            with mock.patch.object(r.time, "time", clock):
                with self.assertRaises(r.CopyBusy) as caught:
                    r.acquire_copy_lock(self.wt, rule=self.rule(max_wait_s=30, end_stale_after_s=10))
        self.assertTrue(str(caught.exception).startswith("HEAVY_COPY_BUSY: copy example-app-a1b2c3d4e5 still busy after"))
        self.assertGreaterEqual(ended.call_count, 1)

    def test_waiters_do_not_make_each_other_wait_in_shadow(self):
        with mock.patch.object(r, "process_copy_paths", return_value=[self.lock_path]), \
                mock.patch.object(r, "copy_has_process", side_effect=lambda wt, paths=None: bool(paths)), \
                mock.patch.object(r.time, "sleep", side_effect=InterruptedError):
            r.acquire_copy_lock(self.wt, rule=self.rule()).close()   # shadow (ignore_waiters False), switch on
            with self.assertRaises(InterruptedError):     # enabled false: the old wait
                r.acquire_copy_lock(self.wt, rule=self.rule(enabled=False))
            with self.assertRaises(InterruptedError):     # no rule sent (older caller): the old wait
                r.acquire_copy_lock(self.wt)

    def test_the_run_ends_with_75_and_the_reaper_and_reservation_are_wired(self):
        source = read(r.__file__)
        body = source[source.index("        lf = acquire_copy_lock(wt,"):]
        self.assertLess(body.index("except CopyBusy as error:"), body.index("sys.exit(COPY_BUSY_EXIT)"))
        self.assertIn("ended = reap_copy_holders(wt, busy_rule, dry)", source)
        self.assertIn("held = reserve_copy_holders(wt, rule, req[\"job\"])", source)
        self.assertIn('raise RuntimeError("HEAVY_COPY_BUSY: %s: %s" % (req["wt_name"], held))', source)


if __name__ == "__main__":
    unittest.main()


class SharedScan(unittest.TestCase):
    """one lsof scan per host per LSOF_CACHE_S, shared by all runners."""
    def test_one_scan_serves_many_callers_and_excludes_are_applied_after(self):
        base = tempfile.mkdtemp(prefix="lsof-fixture-")
        self.addCleanup(shutil.rmtree, base, True)
        out = "p10\nfcwd\nn/b/wt/a\np11\nn/b/wt/a/.heavy/lock\np12\nn/elsewhere\n"
        calls = []

        def fake(argv, **kw):
            calls.append(argv)
            return mock.Mock(returncode=0, stdout=out, stderr="")
        with mock.patch.object(r, "BASE", base), mock.patch.object(r.subprocess, "run", fake):
            r.process_copy_paths(["/b/wt/a"], max_age_s=3)
            r.process_copy_paths(["/b/wt/a"], max_age_s=3)
            self.assertEqual(len(calls), 2)          # not a runner base (no wt/, tmp/): no shared file, no new folder
            self.assertEqual(os.listdir(base), [])
        os.makedirs(os.path.join(base, "wt"))
        os.makedirs(os.path.join(base, "tmp"))
        calls = []

        def fake(argv, **kw):
            calls.append(argv)
            return mock.Mock(returncode=0, stdout=out, stderr="")
        with mock.patch.object(r, "BASE", base), mock.patch.object(r.subprocess, "run", fake):
            self.assertEqual(r.process_copy_paths(["/b/wt/a"], max_age_s=3), ["/b/wt/a", "/b/wt/a/.heavy/lock"])
            self.assertEqual(r.process_copy_paths(["/b/wt/a"], exclude_pids=(10,), max_age_s=3), ["/b/wt/a/.heavy/lock"])
            self.assertEqual(len(calls), 1)                       # the second call used the shared scan
            r.process_copy_paths(["/b/wt/a"])
            self.assertEqual(len(calls), 2)                       # by default (a removal decision) a fresh scan
        source = read(os.path.join(ROOT, "router", "remote", "cr_remote.py"))
        self.assertIn("process_copy_paths([wt], exclude_pids=(os.getpid(),), max_age_s=LSOF_CACHE_S)   # polled", source)

    def test_a_writer_is_not_starved_by_overlapping_readers(self):
        """Readers that overlap without a gap held LOCK_SH for 472 s against an ingest. With the
        turnstile a waiting writer gets the lock once the readers in flight end, and a new reader waits behind it."""
        import fcntl, threading
        base = tempfile.mkdtemp(prefix="turn-fixture-")
        self.addCleanup(shutil.rmtree, base, True)
        mirror = os.path.join(base, "m.git")
        order, stop = [], threading.Event()
        def reader(i):
            while not stop.is_set():
                with open(mirror + ".lock", "a") as lock:
                    r.mirror_lock_take(lock, r.mirror_lock_turn(mirror), fcntl.LOCK_SH, time.monotonic() + 20, poll_s=0.01)
                    order.append("r")
                    time.sleep(0.05)               # two readers overlap: there is never a moment without LOCK_SH
        threads = [threading.Thread(target=reader, args=(i,), daemon=True) for i in range(2)]
        for t in threads:
            t.start()
            time.sleep(0.025)
        time.sleep(0.2)
        t0 = time.monotonic()
        with open(mirror + ".lock", "a") as lock:
            r.mirror_lock_take(lock, r.mirror_lock_turn(mirror), fcntl.LOCK_EX, time.monotonic() + 5, poll_s=0.01)
            waited = time.monotonic() - t0
            order.append("W")
        stop.set()
        for t in threads:
            t.join(5)
        self.assertLess(waited, 1.0)
        with open(mirror + ".lock", "a") as lock, open(mirror + ".turn", "a") as turn:
            fcntl.flock(turn, fcntl.LOCK_EX)           # a writer waits holding the turnstile: a reader times out
            with self.assertRaises(RuntimeError):
                with open(mirror + ".lock", "a") as other:
                    r.mirror_lock_take(other, mirror + ".turn", fcntl.LOCK_SH, time.monotonic() + 0.2, poll_s=0.01)

    def test_seed_checkouts_have_bounded_slots(self):
        base = tempfile.mkdtemp(prefix="slot-fixture-")
        self.addCleanup(shutil.rmtree, base, True)
        with mock.patch.object(copy_stage, "GIT_SEED_CHECKOUT_SLOTS", 2):
            with copy_stage.git_seed_checkout_slot(base, 5) as a, copy_stage.git_seed_checkout_slot(base, 5) as b:
                self.assertEqual(sorted((a, b)), [0, 1])
                with self.assertRaises(RuntimeError):
                    with copy_stage.git_seed_checkout_slot(base, 0.1):
                        pass
