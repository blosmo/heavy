"""Retire complete idle mirror caches only while the caller can recover each object."""
from contextlib import redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
import mirror_retention
from remote import cr_remote as remote


class MirrorRetentionTest(unittest.TestCase):
    key = "owner__project"

    def git(self, path, *args, input=None):
        return subprocess.run(["git", "-C", str(path), *args], input=input, capture_output=True,
                              text=True, check=True, timeout=10).stdout.strip()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        runner = self.root / "runner"
        self.source = self.root / "source"
        self.source.mkdir()
        for name in ("wt", "trees", "nmcache", "mirrors", "owners", "tmp"):
            (runner / name).mkdir(parents=True)
        overrides = {"BASE": str(runner), "LINUX": False,
                     "running_jobs": mock.Mock(return_value=[]),
                     "available_storage_bytes": mock.Mock(return_value=32 * 2**30),
                     "contains_mount": mock.Mock(return_value=False),
                     "copy_has_process": mock.Mock(return_value=False)}
        for name, value in overrides.items():
            patch = mock.patch.object(remote, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(mirror_retention.source_objects.cache_clear)
        self.runner = runner
        self.git(self.source, "init", "-q")
        (self.source / "asset.txt").write_text("rebuildable mirror data\n")
        self.git(self.source, "add", "asset.txt")
        self.git(self.source, "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                 "commit", "-qm", "published fixture")
        self.sha = self.git(self.source, "rev-parse", "HEAD")
        self.git(self.source, "update-ref", "refs/remotes/origin/main", self.sha)
        self.mirror = Path(remote.git_seed_mirror(self.key))
        self.restore()
        self.age(self.mirror, 4000)

    def restore(self):
        self.git(self.mirror, "fetch", "-q", "--no-tags", "--no-write-fetch-head", str(self.source),
                 self.sha + ":refs/heavy/" + self.sha)

    def age(self, path, age_s):
        old = time.time() - age_s
        os.utime(path, (old, old))

    def approvals(self):
        backend = mock.Mock()
        def inventory(_, timeout, input):
            with mock.patch.object(sys, "stdin", io.StringIO(input)), redirect_stdout(io.StringIO()) as out:
                remote.cmd_mac_mirror_candidates()
            return mock.Mock(returncode=0, stdout=out.getvalue())
        backend._ssh.side_effect = inventory
        return mirror_retention.verify_mirrors(backend, {self.key: str(self.source)}, 37.5, 20, 1800)

    def budget(self, approvals, dry=False):
        return remote.trim_mac_storage({"warm_gib": 20}, {"min_free_gb": 37.5, "verified_mirrors": approvals},
                                       [], dry=dry)

    def test_idle_covered_mirror_uses_budget_and_restores_exact_commit(self):
        approvals = self.approvals()
        self.assertIn(self.key, approvals)
        preview = self.budget(approvals, dry=True)
        self.assertEqual([row["kind"] for row in preview["deleted"]], ["mirror"])
        self.assertTrue(self.mirror.exists())
        repaired = self.budget(approvals)
        self.assertEqual(repaired["allocated_bytes_after"], 0)
        self.assertFalse(self.mirror.exists())
        remote.git_seed_mirror(self.key)
        self.restore()
        data = self.git(self.mirror, "show", self.sha + ":asset.txt")
        self.assertEqual(data, "rebuildable mirror data")

    def test_unique_object_prevents_approval_and_invalidates_old_proof(self):
        approvals = self.approvals()
        self.git(self.mirror, "hash-object", "-w", "--stdin", input="unpublished\n")
        self.assertEqual(self.approvals(), {})
        self.assertEqual(self.budget(approvals)["deleted"], [])
        self.assertTrue(self.mirror.exists())

    def test_a_finished_borrower_and_a_locked_mirror_keep_the_cache(self):
        approvals = self.approvals()
        path = self.runner / "wt" / "ovl-job" / ".git" / "objects" / "info"
        path.mkdir(parents=True)
        (path / "alternates").write_text(str(self.mirror / "objects") + "\n")
        self.assertEqual(self.approvals(), {})
        self.assertEqual(self.budget(approvals)["deleted"], [])
        (path / "alternates").unlink()
        with Path(str(self.mirror) + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.budget(approvals)["deleted"], [])
        self.assertTrue(self.mirror.exists())

    def test_a_job_pin_blocks_even_if_objects_are_published(self):
        self.git(self.mirror, "update-ref", "refs/heavy-jobs/job", self.sha)
        self.assertEqual(self.approvals(), {})

    def test_named_mirror_with_gc_log_stays_out_of_inventory_and_retirement(self):
        approvals = self.approvals()
        self.assertIn(self.key, approvals)
        (self.mirror / "gc.log").write_text("warning: There are too many unreachable loose objects\n")
        self.age(self.mirror, 4000)
        self.assertEqual(self.approvals(), {})
        self.assertEqual(self.budget(approvals)["deleted"], [])
        self.assertTrue(self.mirror.is_dir())

    def commit_mirror(self, age_s):
        sha = self.git(self.source, "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                       "commit-tree", "HEAD^{tree}", input="seed fixture %d\n" % age_s)
        path = Path(remote.git_seed_mirror("remote-ref__" + sha))
        self.git(path, "fetch", "-q", "--no-tags", "--no-write-fetch-head", str(self.source),
                 sha + ":refs/heavy/" + sha)
        old = time.time() - age_s
        stamp = Path(str(path) + ".used")
        stamp.touch()
        os.utime(stamp, (old, old))
        os.utime(path, (old, old))
        return path, sha

    def commit_budget(self, cap_gib, dry=False, min_free_gb=0):
        with mock.patch.object(remote, "mac_storage_sizes",
                               side_effect=lambda paths, timeout: dict.fromkeys(paths, 2**30)):
            return remote.trim_mac_storage({"warm_gib": cap_gib}, {"min_free_gb": min_free_gb}, [], dry)

    def test_commit_mirrors_with_gc_log_trim_oldest_safe_mirrors_until_cap(self):
        borrowed, sha = self.commit_mirror(7500)
        oldest, _ = self.commit_mirror(5000)
        second, _ = self.commit_mirror(4500)
        newest, _ = self.commit_mirror(4000)
        for path, age_s in ((borrowed, 7500), (oldest, 5000), (second, 4500), (newest, 4000)):
            (path / "gc.log").write_text("warning: There are too many unreachable loose objects\n")
            self.age(path, age_s)

        symlink, _ = self.commit_mirror(7000)
        (symlink / "gc.log").symlink_to("description")
        self.age(symlink, 7000)
        directory, _ = self.commit_mirror(6500)
        (directory / "gc.log").mkdir()
        self.age(directory, 6500)
        extra, _ = self.commit_mirror(6000)
        (extra / "unrecognized").touch()
        self.age(extra, 6000)

        copy = self.runner / "wt" / "ovl-job"
        copy.mkdir()
        self.git(copy, "init", "-q")
        objects = copy / ".git" / "objects"
        (objects / "info" / "alternates").write_text(os.path.relpath(borrowed / "objects", objects) + "\n")
        self.assertEqual(self.git(copy, "show", sha + ":asset.txt"), "rebuildable mirror data")

        preview = self.commit_budget(6, dry=True)
        expected = [str(path.relative_to(self.runner)) for path in (oldest, second)]
        self.assertEqual(preview["allocated_bytes_before"], 8 * 2**30)
        self.assertEqual([row["name"] for row in preview["deleted"]], expected)
        self.assertTrue(oldest.exists())

        applied = self.commit_budget(6)
        self.assertEqual([row["name"] for row in applied["deleted"]], expected)
        self.assertEqual(applied["allocated_bytes_after"], 6 * 2**30)
        self.assertFalse(oldest.exists())
        self.assertFalse(second.exists())
        for path in (borrowed, newest, symlink, directory, extra):
            self.assertTrue(path.is_dir(), path)
        self.assertEqual(self.git(copy, "show", sha + ":asset.txt"), "rebuildable mirror data")

    def test_commit_mirrors_keep_pins_leases_and_recent_use(self):
        pinned, sha = self.commit_mirror(6000)
        self.git(pinned, "update-ref", "refs/heavy-jobs/job", sha)
        leased, _ = self.commit_mirror(5000)
        recent, _ = self.commit_mirror(1)
        idle, _ = self.commit_mirror(4000)
        with Path(str(leased) + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            self.assertEqual([row["name"] for row in self.commit_budget(1)["deleted"]],
                             [str(idle.relative_to(self.runner))])
        for path in (pinned, leased, recent):
            self.assertTrue(path.exists())

    def test_commit_mirrors_stay_below_cap_even_with_low_disk_headroom(self):
        idle, _ = self.commit_mirror(4000)
        self.assertEqual(self.commit_budget(2, dry=True, min_free_gb=37.5)["deleted"], [])
        self.assertTrue(idle.exists())

    def test_active_copy_reservation_and_running_job_hold_commit_mirrors(self):
        idle, _ = self.commit_mirror(4000)
        receipt = self.runner / "owners" / "job.json"
        receipt.write_text(json.dumps({"job": "job", "wt_name": "ovl-job", "state": "reserved"}))
        self.assertEqual(self.commit_budget(1, dry=True)["deleted"], [])
        receipt.unlink()
        with mock.patch.object(remote, "running_jobs", return_value=[{"job": "job", "wt_name": "ovl-job"}]):
            self.assertEqual(self.commit_budget(1, dry=True)["deleted"], [])
        self.assertEqual([row["name"] for row in self.commit_budget(1, dry=True)["deleted"]],
                         [str(idle.relative_to(self.runner))])
