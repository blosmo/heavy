"""Cleanup never removes a release, copy, job root or slot that a live process still uses."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "router"))
import cleanup
import release_cleanup
from remote import cr_remote

CLIENT = """
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import heavy
print("ready", flush=True)
sys.stdin.readline()
import ssh_transport
print("imported", ssh_transport.__name__, flush=True)
"""


def age(path, seconds):
    when = time.time() - seconds
    for folder, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(folder, name), (when, when), follow_symlinks=False)
    os.utime(path, (when, when), follow_symlinks=False)


def stop(process):
    if process.poll() is None:
        process.kill()
    process.communicate()


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)


class ReleaseLease(Folder):
    def test_cleanup_keeps_the_release_a_live_heavy_client_runs_from(self):
        base = self.tmp / "repo"
        commits = [letter * 40 for letter in "abc"]
        shutil.copytree(ROOT / "router", base / "releases" / commits[0] / "router",
                        ignore=shutil.ignore_patterns("__pycache__", "test"))
        shutil.copytree(ROOT / "config", base / "releases" / commits[0] / "config")
        for commit in commits:
            release = base / "releases" / commit
            (release / "router").mkdir(parents=True, exist_ok=True)
            (release / "DEPLOY.json").write_text(json.dumps({"commit": commit, "live_hash": "0" * 64}))
        (base / "current").symlink_to("releases/" + commits[0])
        client = subprocess.Popen([sys.executable, "-B", "-c", CLIENT, str(base / "current" / "router")],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(stop, client)
        self.assertEqual(client.stdout.readline().strip(), "ready")
        (base / "current").unlink()
        (base / "current").symlink_to("releases/" + commits[2])
        (base / "previous").symlink_to("releases/" + commits[1])
        for hours, commit in ((96, commits[0]), (72, commits[1]), (72, commits[2])):
            age(base / "releases" / commit, hours * 3600)
        rule = {"keep": 2, "min_age_h": 24}
        with mock.patch.object(release_cleanup, "copy_has_process", return_value=False):
            result = release_cleanup.clean_releases(str(base), str(base / "src"), rule, verified_commits=commits)
        self.assertEqual(result["deleted"], [], result)
        self.assertEqual(result["errors"], [])
        self.assertIn({"commit": commits[0], "reason": "release in use by a live process"}, result["kept"])
        result = release_cleanup.clean_releases(str(base), str(base / "src"), rule, verified_commits=commits)
        self.assertEqual(result["deleted"], [], result)
        self.assertTrue((base / "releases" / commits[0] / "router" / "ssh_transport.py").is_file())
        client.stdin.write("go\n")
        client.stdin.flush()
        self.assertEqual(client.stdout.readline().strip(), "imported ssh_transport")
        self.assertEqual(client.wait(timeout=10), 0)

    def test_cleanup_removes_an_old_release_no_process_holds(self):
        base = self.tmp / "repo"
        commits = [letter * 40 for letter in "abc"]
        for commit in commits:
            release = base / "releases" / commit
            (release / "router").mkdir(parents=True)
            (release / "router" / "heavy.py").write_text("")
            (release / "DEPLOY.json").write_text(json.dumps({"commit": commit, "live_hash": "0" * 64}))
            age(release, 96 * 3600 if commit == commits[0] else 72 * 3600)
        (base / "current").symlink_to("releases/" + commits[2])
        (base / "previous").symlink_to("releases/" + commits[1])
        result = release_cleanup.clean_releases(str(base), str(base / "src"), {"keep": 2, "min_age_h": 24},
                                                verified_commits=commits)
        self.assertEqual([row["commit"] for row in result["deleted"]], [commits[0]], result)
        self.assertFalse((base / "releases" / commits[0]).exists())


class CopyRace(Folder):
    def setUp(self):
        super().setUp()
        self.base = self.tmp / "base"
        patch = mock.patch.object(cr_remote, "BASE", str(self.base))
        patch.start()
        self.addCleanup(patch.stop)
        cr_remote.ensure_dirs()

    def old_copy(self, name):
        wt = self.base / "wt" / name
        (wt / ".heavy").mkdir(parents=True)
        (wt / "src").mkdir()
        (wt / "src" / "index.ts").write_text("synced\n")
        (wt / ".heavy" / "source").write_text("/src/web")
        (wt / ".heavy" / "lock").touch()
        age(wt, 7200)
        return wt

    def test_runner_never_holds_the_lock_of_a_copy_cleanup_removed(self):
        wt = self.old_copy("web")
        state = {"calls": 0}
        real_contains_mount = cr_remote.contains_mount

        def waiter():
            try:
                state["lock"] = cr_remote.acquire_copy_lock(str(wt))
            except cr_remote.CopyBusy as error:
                state["busy"] = str(error)

        thread = threading.Thread(target=waiter, daemon=True)

        def contains_mount(path):
            state["calls"] += 1
            if state["calls"] == 2:
                thread.start()
                time.sleep(0.3)
            return real_contains_mount(path)

        with mock.patch.object(cr_remote, "contains_mount", side_effect=contains_mount):
            cr_remote.rm_tree(str(wt), min_idle_s=1800, claims_snapshot=cr_remote.claimed_copies())
        thread.join(10)
        self.assertFalse(wt.exists())
        lock = state.get("lock")
        if lock is not None:
            held = os.fstat(lock.fileno())
            lock.close()
            self.fail("runner holds a lock on a removed copy (st_nlink=%d)" % held.st_nlink)
        self.assertIn("HEAVY_COPY_BUSY", state.get("busy", ""))


class JobRoots(Folder):
    def setUp(self):
        super().setUp()
        self.shared = self.tmp / "var-tmp"
        self.shared.mkdir()
        self.bases = [str(self.tmp / name) for name in ("active", "gate")]
        patch = mock.patch.object(cr_remote, "JOB_ROOT_BASE", str(self.shared))
        patch.start()
        self.addCleanup(patch.stop)
        for base in self.bases:
            with mock.patch.object(cr_remote, "BASE", base):
                cr_remote.ensure_dirs()

    def start(self, base, job, **fields):
        with mock.patch.object(cr_remote, "BASE", base):
            record = cr_remote.begin_storage({"job_id": job, "wt_name": "web", "worktree": "/src/web"})
            if fields:
                record.update(fields)
                cr_remote.save_storage(record)
        age(record["root"], 7200)
        return record["root"]

    def reap(self, base, **kw):
        with mock.patch.object(cr_remote, "BASE", base):
            live = {j.get("job") for j in cr_remote.running_jobs(prune=False)}
            return cr_remote.reap_job_roots(live, idle_s=1800, bases={str(self.shared)}, cwds=[], **kw)

    def dead_pid(self):
        process = subprocess.Popen([sys.executable, "-c", ""])
        process.wait()
        return process.pid

    def test_root_is_kept_while_its_running_record_is_rewritten(self):
        job = "20261204020000-beef"
        root = self.start(self.bases[0], job)
        Path(self.bases[0], "running", job + ".json").write_text("")
        self.assertEqual(self.reap(self.bases[0]), [])
        self.assertTrue(os.path.isdir(root))

    def test_live_root_of_another_base_is_kept_without_its_base(self):
        job = "20261204010000-abcd"
        root = self.start(self.bases[1], job)
        self.assertEqual(self.reap(self.bases[0]), [])
        self.assertTrue(os.path.isdir(root))

    def test_live_root_of_another_listed_base_is_kept(self):
        job = "20261204010000-abce"
        root = self.start(self.bases[1], job)
        self.assertEqual(self.reap(self.bases[0], owner_bases=self.bases), [])
        self.assertTrue(os.path.isdir(root))

    def test_ended_root_of_another_listed_base_is_reaped(self):
        job = "20261204010000-abcf"
        root = self.start(self.bases[1], job, state="finished", runner_pid=self.dead_pid(), pgid=None)
        reaped = self.reap(self.bases[0], owner_bases=self.bases)
        self.assertEqual([row["job"] for row in reaped], [job])
        self.assertFalse(os.path.exists(root))

    def test_root_holding_a_mount_is_kept(self):
        job = "20261204010000-abd0"
        root = self.start(self.bases[0], job, state="finished", runner_pid=self.dead_pid(), pgid=None)
        with mock.patch.object(cr_remote, "contains_mount", side_effect=lambda path: path.startswith(root)):
            self.assertEqual(self.reap(self.bases[0]), [])
        self.assertTrue(os.path.isdir(root))

    def test_empty_scratch_skips_a_folder_holding_a_mount(self):
        job = "20261204010000-abd1"
        root = self.start(self.bases[0], job)
        mounted = Path(root, "tmp", "mounted")
        mounted.mkdir()
        (mounted / "data").write_text("other file system\n")
        with mock.patch.object(cr_remote, "contains_mount",
                               side_effect=lambda path: (str(mounted) + "/").startswith(path.rstrip("/") + "/")):
            cr_remote.empty_scratch({"job": job, "root": root, "pgid": None})
        self.assertTrue((mounted / "data").is_file())


class SlotTrees(Folder):
    def test_slot_with_a_live_reader_is_kept_after_heavy_died(self):
        source = self.tmp / "trees" / "0123456789ab"
        for n in range(2):
            (source / ("slot-%d" % n) / "web" / "src").mkdir(parents=True)
            (source / ("slot-%d" % n) / "web" / "src" / "big.bin").write_text("x" * 4096)
            (source / ("slot-%d.lock" % n)).touch()
            age(source / ("slot-%d" % n), (2 - n) * 3600)
        reader = subprocess.Popen(["/bin/sleep", "60"], cwd=str(source / "slot-0" / "web"))
        self.addCleanup(stop, reader)
        result = cleanup.clean_slot_trees(str(self.tmp / "trees"), 1)
        self.assertEqual(result["deleted"], [], result)
        self.assertTrue((source / "slot-0" / "web" / "src" / "big.bin").is_file())
        stop(reader)
        result = cleanup.clean_slot_trees(str(self.tmp / "trees"), 1)
        self.assertEqual([row["path"] for row in result["deleted"]], [str(source / "slot-0")], result)

    def test_next_ref_run_does_not_take_over_a_slot_a_reader_still_uses(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        subprocess.run(git + ["init", "-q"], check=True)
        (repo / "a.txt").write_text("one\n")
        subprocess.run(git + ["add", "a.txt"], check=True)
        subprocess.run(git + ["commit", "-qm", "one"], check=True)
        commit = subprocess.run(git + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        config = self.tmp / "routing.json"
        config.write_text(json.dumps({"worktree_slots": {"max_slots": 2, "min_free_gb": 0}}))
        heavy = cleanup.heavy
        for name, value in {"DATA": str(self.tmp), "WORKTREE_SLOT_DIR": str(self.tmp / "trees"),
                            "INSTALLED_CONFIG": str(config), "WORKTREE_SLOT_WAIT_S": 0.05, "say": lambda msg: None}.items():
            patch = mock.patch.object(heavy, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(heavy._REF_JOB.clear)
        self.addCleanup(heavy.ref_release_checkout)
        heavy._REF_JOB.clear()
        heavy._REF_JOB["orig_cwd"] = os.getcwd()
        first = heavy.ref_checkout(str(repo), commit)
        heavy._REF_JOB.pop("checkout")["lock"].close()
        reader = subprocess.Popen(["/bin/sleep", "60"], cwd=first)
        self.addCleanup(stop, reader)
        second = heavy.ref_checkout(str(repo), commit)
        self.assertNotEqual(os.path.dirname(second), os.path.dirname(first))
        self.assertTrue(os.path.isfile(os.path.join(first, "a.txt")))


if __name__ == "__main__":
    unittest.main()
