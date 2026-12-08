"""D2 storage accounting, output leases and copy lifecycle."""
import os
from pathlib import Path
import json
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
from remote import cr_remote as remote


class MacStorageBudget(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ("wt", "trees", "nmcache", "mirrors", "owners", "tmp"):
            (self.root / name).mkdir()
        for name, value in {"BASE": str(self.root), "TREES_DIR": str(self.root / "trees"),
                            "OVERLAY_DIR": str(self.root / "ovl"),
                            "OVERLAY_LOG": str(self.root / "overlay.jsonl"), "LINUX": False}.items():
            patch = mock.patch.object(remote, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_pressure_removes_88_unsized_ended_copies_in_use_order(self):
        now = time.time()
        copies = []

        def make_copy(name, used, **receipt):
            path = self.root / "wt" / name
            marker = path / ".heavy" / "last_used"
            marker.parent.mkdir(parents=True)
            marker.touch()
            for entry in (marker, marker.parent, path):
                os.utime(entry, (used, used))
            remote.save_storage(dict(job=name, wt_name=name, **receipt))
            return path

        for i in reversed(range(88)):
            used = now - 7200 - i
            copies.append(make_copy(f"repo-{i:02}", used, state="finished",
                                    finished_at=used, outputs_saved=True))
        spare = make_copy("spare", now - 3600, state="finished",
                          finished_at=now - 3600, outputs_saved=True)
        pending = make_copy("pending", now - 9000, state="finished",
                            finished_at=now - 9000, copy_outputs_pending=True)
        live = make_copy("live", now - 9000, state="running")

        def actual_free():
            return 1000 + sum(not path.exists() for path in copies) * 100

        with mock.patch.object(remote, "mac_storage_sizes", return_value={}), \
             mock.patch.object(remote, "available_storage_bytes", side_effect=actual_free), \
             mock.patch.object(remote, "copy_has_process", return_value=False), \
             mock.patch.object(remote, "contains_mount", return_value=False):
            result = remote.trim_mac_storage({"warm_gib": 20},
                                             {"min_free_gb": 12000 / 1e9, "dependency_floor_gb": 9800 / 1e9}, [])

        self.assertEqual(len(result["deleted"]), 88)
        self.assertEqual([row["name"] for row in result["deleted"]],
                         [str(path.relative_to(self.root)) for path in copies])
        self.assertTrue(all(row["bytes"] is None and row["gb"] == 0.0 for row in result["deleted"]))
        self.assertEqual(result["free_bytes_after"], 9800)
        self.assertTrue(result["reading"]["inventory_complete"])
        self.assertFalse(result["reading"]["complete"])
        self.assertEqual(result["reading"]["unmeasured_copies"], 3)
        self.assertFalse(any(path.exists() for path in copies))
        self.assertTrue(all(path.exists() for path in (spare, pending, live)))

    def test_budget_estimates_unsized_copies_and_removes_oldest_ended_jobs(self):
        old = time.time() - 7200
        gib = 2**30

        def make_copy(name, used, **receipt):
            copy = self.root / "wt" / name
            marker = copy / ".heavy" / "last_used"
            marker.parent.mkdir(parents=True)
            marker.touch()
            for path in (marker, marker.parent, copy):
                os.utime(path, (used, used))
            remote.save_storage(dict(job=name.removeprefix("ovl-"), wt_name=name, **receipt))
            return copy

        copies = [make_copy(f"repo-{i:02}", old + i, state="finished",
                            finished_at=old + i, outputs_saved=True) for i in range(42)]
        overlay = make_copy("ovl-20260101173241-0d3b", old - 1, state="finished",
                            finished_at=old - 1, outputs_saved=True)
        kept = [
            make_copy("active", old - 20, state="running"),
            make_copy("pending", old - 20, state="finished", finished_at=old - 20,
                      copy_outputs_pending=True),
            make_copy("source-keep", old - 20, state="finished", finished_at=old - 20, outputs_saved=True),
        ]
        for i in range(5):
            make_copy(f"sized-{i}", old + 60, state="finished", finished_at=old + 60,
                      outputs_saved=True, sizes={"copy": gib})
        request = {"min_free_gb": 30, "wt_prerequisites": {"source-keep": "/keep"}}
        with mock.patch.object(remote, "available_storage_bytes", return_value=60 * gib), \
             mock.patch.object(remote, "copy_has_process", return_value=False), \
             mock.patch.object(remote, "contains_mount", return_value=False), \
             mock.patch.object(remote, "mounts_under", return_value=[]):
            result = remote.trim_mac_storage({"warm_gib": 32}, request, [])

        expected = [overlay, *copies[:18]]
        self.assertEqual(result["estimated_bytes_before"], 51 * gib)
        self.assertEqual(result["estimated_bytes_after"], 32 * gib)
        self.assertEqual(result["allocated_bytes_after"], 5 * gib)
        self.assertEqual([row["name"] for row in result["deleted"]],
                         [str(copy.relative_to(self.root)) for copy in expected])
        self.assertTrue(all(row["bytes"] is None for row in result["deleted"]))
        self.assertFalse(any(copy.exists() for copy in expected))
        self.assertTrue(all(copy.exists() for copy in [*copies[18:], *kept]))

    def test_copy_in_cushion_does_not_evict_unsized_copy(self):
        copy = self.root / "wt" / "repo"
        marker = copy / ".heavy" / "last_used"
        marker.parent.mkdir(parents=True)
        marker.touch()
        old = time.time() - 7200
        for path in (marker, marker.parent, copy):
            os.utime(path, (old, old))
        remote.save_storage(dict(job="ended", wt_name=copy.name, state="finished",
                                 finished_at=old, outputs_saved=True))
        with mock.patch.object(remote, "available_storage_bytes", return_value=35 * 10**9), \
             mock.patch.object(remote, "copy_has_process", return_value=False), \
             mock.patch.object(remote, "contains_mount", return_value=False):
            result = remote.trim_mac_storage({"warm_gib": 32},
                                             {"min_free_gb": 40, "dependency_floor_gb": 30}, [])
        self.assertEqual(result["deleted"], [])
        self.assertTrue(copy.exists())

    def test_unsized_idle_dependencies_recover_admission_headroom(self):
        old = time.time() - 7200
        active, cold, spare, fresh = [self.root / "nmcache" / (digit * 20) for digit in "abcd"]
        for path, used in ((active, old), (cold, old + 60), (spare, old + 120), (fresh, time.time())):
            path.mkdir()
            os.utime(path, (used, used))
        job = "20260101120359-7ec7"
        copy = self.root / "wt" / ("ovl-" + job)
        modules = copy / "node_modules"
        modules.mkdir(parents=True)
        (modules / ".heavy-hash").write_text(active.name)
        remote.save_storage(dict(job=job, wt_name=copy.name, state="running", sizes={"copy": 0}))
        jobs = [dict(job=job, wt_name=copy.name, disk_need_gb=5)]
        budget = {"warm_gib": 20}
        policy = dict(enabled=True, floor_gb=30, copy_gb=6, default_need_gb=5,
                      min_idle_s=1800, storage_budget=budget)

        def actual_free():
            return (34 if cold.exists() else 37) * 10**9

        with mock.patch.object(remote, "mac_storage_sizes", return_value={str(fresh): 21 * 2**30}), \
             mock.patch.object(remote, "available_storage_bytes", side_effect=actual_free), \
             mock.patch.object(remote, "copy_has_process", return_value=False), \
             mock.patch.object(remote, "contains_mount", return_value=False):
            request = remote.pressure_request(policy, jobs, 34)
            result = remote.trim_mac_storage(budget, request, jobs)

        self.assertEqual([(row["name"], row["bytes"]) for row in result["deleted"]],
                         [(str(cold.relative_to(self.root)), None)])
        self.assertEqual(result["free_bytes_after"], 37 * 10**9)
        self.assertFalse(result["reading"]["complete"])
        self.assertEqual(result["reading"]["unmeasured_copies"], 0)
        self.assertTrue(all(path.exists() for path in (active, spare, fresh, copy)))

    def test_shared_budget_keeps_dependency_hits_and_leased_output(self):
        tree = self.root / "trees" / "owner__repo" / ("b" * 40)
        cache = self.root / "nmcache" / ("d" * 20)
        copy = self.root / "wt" / "repo-123"
        leased = self.root / "wt" / "ovl-20260101025831-e0e8"
        for path in (tree, cache, copy / ".heavy", leased):
            path.mkdir(parents=True)
        (copy / ".heavy" / "last_used").touch()
        old = time.time() - 3600
        for path in (copy / ".heavy" / "last_used", copy / ".heavy", copy):
            os.utime(path, (old, old))
        remote.save_storage(dict(job="ended", wt_name=copy.name, state="finished", finished_at=old,
                                 outputs_saved=True, sizes={"copy": 2**30}))
        remote.save_storage(dict(job="leased", wt_name=leased.name, state="finished", finished_at=old,
                                 copy_outputs_pending=True, sizes={"copy": 2**30}))
        sizes = {str(tree): 2**30, str(cache): 2**30}

        def scan(paths, timeout):
            return {path: sizes[path] for path in paths}

        with mock.patch.object(remote, "mac_storage_sizes", side_effect=scan), \
             mock.patch.object(remote, "process_copy_paths", return_value=[]), \
             mock.patch.object(remote, "copy_has_process", return_value=False), \
             mock.patch.object(remote, "contains_mount", return_value=False):
            result = remote.trim_mac_storage({"warm_gib": 3}, {}, [], dry=True)
        self.assertEqual([record["kind"] for record in result["deleted"]], ["copy"])
        self.assertEqual(result["held"]["job_copies"], 1)
        self.assertEqual(result["allocated_bytes"]["held-copy"], 2**30)
        self.assertEqual(result["allocated_bytes_after"], 3 * 2**30)
        working = result["warm_working_set"]
        self.assertEqual(working["remaining_bytes"], {"held-copy": 2**30, "copy": 0,
                                                      "tree": 2**30, "nmcache": 2**30})
        self.assertEqual(working["ineligible_bytes"]["held-copy"], 2**30)
        self.assertEqual(working["remaining_tree_bytes_by_repo"], {"owner__repo": 2**30})
        self.assertTrue(all(path.exists() for path in (tree, cache, copy, leased)))

    def test_background_copy_measurement_catches_up_while_jobs_run(self):
        old = time.time() - 3600
        paths = {}
        for i in range(46):
            name = f"repo-{i:02}"
            copy = self.root / "wt" / name
            marker = copy / ".heavy" / "last_used"
            marker.parent.mkdir(parents=True)
            marker.touch()
            os.utime(marker, (old, old))
            paths[str(copy)] = name
            remote.save_storage(dict(job=name, wt_name=name, state="finished", finished_at=old,
                                     outputs_saved=True))
        scans = []

        def scan(entries, timeout):
            scans.extend(entries)
            return {path: 4096 for path in entries if paths[path] != "repo-00" or scans.count(path) > 1}

        with mock.patch.object(remote, "running_jobs", return_value=[{"wt_name": "repo-45"}]), \
             mock.patch.object(remote, "mac_storage_sizes", side_effect=scan):
            remote.refresh_mac_copy_size()
            self.assertEqual(len(scans), 12)
            for _ in range(5):
                remote.refresh_mac_copy_size()

        measured = {r["job"] for r in remote.copy_owner_receipts() if (r.get("sizes") or {}).get("copy") == 4096}
        self.assertEqual(measured, set(paths.values()) - {"repo-45"})

    def test_budget_episode_only_counts_complete_eligible_passes(self):
        def receipt(at, used=22, complete=True):
            return {"at": at, "used_bytes": used, "cap_bytes": 20, "complete": complete}

        first = remote.mac_budget_episode({}, receipt(1), attempted=True)
        held = remote.mac_budget_episode(first, receipt(2), attempted=False)
        incomplete = remote.mac_budget_episode(held, receipt(3, used=0, complete=False), attempted=True)
        second = remote.mac_budget_episode(incomplete, receipt(4), attempted=True)
        self.assertEqual((second["episode_start"], second["cleanup_passes"]), (1, 2))
        recovered = remote.mac_budget_episode(second, receipt(5, used=19), attempted=True)
        self.assertNotIn("episode_start", recovered)
        restart = remote.mac_budget_episode(recovered, receipt(6), attempted=True)
        self.assertEqual((restart["episode_start"], restart["cleanup_passes"]), (6, 1))
        legacy = remote.mac_budget_episode(receipt(0), receipt(2), attempted=True)
        self.assertTrue(legacy["legacy_episode"])

    def test_budget_protects_recent_trees_and_dependencies(self):
        recent = self.root / "trees" / "owner__repo" / ("a" * 40)
        older = recent.with_name("b" * 40)
        cache = self.root / "nmcache" / ("d" * 20)
        for path in (recent, older, cache):
            path.mkdir(parents=True)
        clock = time.time()
        for path, age in ((recent, 240), (older, 360), (cache, 240)):
            os.utime(path, (clock - age, clock - age))
        sizes = {str(recent): 2**30, str(older): 2**30, str(cache): 2**30}
        with mock.patch.object(remote, "mac_storage_sizes", return_value=sizes), \
             mock.patch.object(remote, "retire_overlay_tree", return_value=True) as retire, \
             mock.patch.object(remote, "process_copy_paths", return_value=[]):
            result = remote.trim_mac_storage({"warm_gib": 1}, {}, [{"job": "live"}], dry=True)
        self.assertEqual([row["name"] for row in result["deleted"]], [str(older.relative_to(self.root))])
        self.assertEqual(result["warm_working_set"]["recent_tree_bytes"], 2**30)
        self.assertEqual(result["warm_working_set"]["nmcache_bytes"], 2**30)
        self.assertEqual(result["warm_working_set"]["running_jobs"], 1)
        self.assertEqual(retire.call_args.args[0], str(older))

    def test_release_hold_measures_storage_without_eviction(self):
        policy = {"enabled": True, "floor_gb": 30, "copy_gb": 6, "default_need_gb": 5,
                  "min_idle_s": 1800, "defer_release": True, "storage_budget": {"warm_gib": 1}}
        jobs = [{"queue_lane": "release"}]
        self.assertIsNone(remote.pressure_request(policy, jobs, 22))
        request = remote.pressure_request(policy, jobs, 22, budget_due=True)
        self.assertTrue(request["measure_only"])
        tree = str(self.root / "trees" / "generated")
        with mock.patch.object(remote, "mac_storage_candidates",
                               return_value=[remote.MacStorageCandidate("tree", tree, 0, True)]), \
             mock.patch.object(remote, "mac_storage_sizes", return_value={tree: 2 * 2**30}), \
             mock.patch.object(remote, "retire_overlay_tree") as remove:
            result = remote.trim_mac_storage({"warm_gib": 1}, request, jobs, dry=True)
        self.assertEqual(result["reading"]["used_bytes"], 2 * 2**30)
        self.assertTrue(result["reading"]["complete"])
        self.assertTrue(result["warm_working_set"]["measure_only"])
        remove.assert_not_called()

    def test_partial_pass_keeps_last_complete_budget_for_admission(self):
        tree = str(self.root / "trees")
        previous = {"at": 1, "used_bytes": 22 * 2**30, "cap_bytes": 20 * 2**30, "complete": True}
        with mock.patch.object(remote, "mac_storage_reading", return_value=previous), \
             mock.patch.object(remote, "mac_storage_candidates",
                               return_value=[remote.MacStorageCandidate("tree", tree, 0, True)]), \
             mock.patch.object(remote, "mac_storage_sizes", return_value={}):
            incomplete = remote.trim_mac_storage({"warm_gib": 20}, {}, [], dry=True)["reading"]
        self.assertFalse(incomplete["complete"])
        self.assertEqual(remote.last_complete_mac_storage(incomplete), previous)
        recovered = dict(previous, at=3, used_bytes=19*2**30)
        self.assertEqual(remote.last_complete_mac_storage(recovered), recovered)

    def test_optional_copy_sizes_use_regular_inventory_refresh(self):
        policy = {"storage_budget": {"warm_gib": 20}}
        reading = {"at": 1000, "cap_bytes": 20 * 2**30, "complete": False, "inventory_complete": True}
        with mock.patch.object(remote, "mac_storage_reading", return_value=reading), \
             mock.patch.object(remote.time, "time", side_effect=[1299, 1300]):
            self.assertFalse(remote.mac_storage_budget_due(policy))
            self.assertTrue(remote.mac_storage_budget_due(policy))

    def test_bulk_disk_scan_recovers_after_an_entry_disappears(self):
        paths = [str(self.root / name) for name in ("mirrors", "gone", "trees")]
        with mock.patch.object(remote.subprocess, "run", side_effect=[
             mock.Mock(stdout=""), mock.Mock(stdout=f"  32\t{paths[0]}\n64\t{paths[2]}\n")]):
            self.assertEqual(remote.mac_storage_sizes(paths), {paths[0]: 32*1024, paths[2]: 64*1024})

    def test_bulk_disk_scan_keeps_complete_rows_after_timeout(self):
        paths = [str(self.root / name) for name in ("mirrors", "gone")]
        partial = f"32\t{paths[0]}\n64\t{paths[1]}".encode()
        timeout = subprocess.TimeoutExpired("du", 1, output=partial)
        with mock.patch.object(remote.subprocess, "run", side_effect=timeout) as scan:
            self.assertEqual(remote.mac_storage_sizes(paths), {paths[0]: 32 * 1024})
        scan.assert_called_once()

    def test_pressure_checks_real_space_after_each_eviction(self):
        rows = [remote.MacStorageCandidate("copy", "/old", 1, True, 10),
                remote.MacStorageCandidate("tree", "/newer", 2, True),
                remote.MacStorageCandidate("nmcache", "/deps", 0, True)]
        with mock.patch.object(remote, "mac_storage_candidates", return_value=rows), \
             mock.patch.object(remote, "mac_storage_sizes", return_value={"/newer": 10, "/deps": 10}), \
             mock.patch.object(remote, "available_storage_bytes", side_effect=[25, 25, 25, 31, 31]), \
             mock.patch.object(remote, "rm_tree") as remove, \
             mock.patch.object(remote, "retire_overlay_tree", return_value=True), \
             mock.patch.object(remote, "process_copy_paths", return_value=[]):
            result = remote.trim_mac_storage({"warm_gib": 20}, {"min_free_gb": 30 / 1e9}, [])
        self.assertEqual([row["kind"] for row in result["deleted"]], ["copy", "tree"])
        remove.assert_called_once()
        self.assertEqual(result["free_bytes_after"] - result["free_bytes_before"], 6)

    def test_expired_reservation_keeps_active_writer_and_releases_dead_one(self):
        job = "20260101025831-e0e8"
        name = "ovl-" + job
        copy = self.root / "wt" / name
        copy.mkdir()
        remote.save_storage({"state": "reserved", "job": job, "wt_name": name})
        old = time.time() - 3601
        for path in (copy, Path(remote.storage_path(job))):
            os.utime(path, (old, old))
        with mock.patch.object(remote, "copy_has_process", return_value=True) as live, \
             mock.patch.object(remote, "contains_mount", return_value=False), \
             mock.patch.object(remote, "running_jobs", return_value=[]), \
             mock.patch.object(remote, "overlay_release") as release:
            self.assertIsNone(remote.release_idle_overlay(name, "test", expire_reservation=True))
            release.assert_not_called()
            live.return_value = False
            remote.release_idle_overlay(name, "test", expire_reservation=True)
        release.assert_called_once_with(name, "expired copy-in reservation", False)

    def test_write_limit_stops_the_job_group_and_reports_growth(self):
        p = {"floor_gb": 30}
        gib = 2**30
        child = mock.Mock(pid=42)
        child.poll.return_value = None
        breach = {}
        with mock.patch.object(remote, "STORAGE_PRESSURE_POLICY", p), \
                mock.patch.object(remote, "mac_job_free_bytes", return_value=34*gib), \
                mock.patch.object(remote.subprocess, "run", side_effect=AssertionError("unexpected du")):
            self.assertIsNone(remote.check_mac_job_growth(41*gib, 5*gib))
        with mock.patch.object(remote, "STORAGE_PRESSURE_POLICY", p), \
                mock.patch.object(remote, "mac_job_free_bytes", return_value=27*gib), \
                mock.patch.object(remote.os, "killpg") as kill:
            remote.watch_mac_job_growth(child, threading.Event(), 34*gib, 5*gib, breach, interval=0)
            self.assertIsNone(remote.check_mac_job_growth(34*gib, 5*gib))
        kill.assert_called_once_with(42, signal.SIGKILL)
        self.assertEqual(breach["growth_bytes"], 7*gib)
        self.assertEqual(breach["source"], "volume_floor")

    def test_nearby_base_clone_matches_fresh_git_checkout(self):
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

        git("init", "-q")
        git("config", "user.name", "Storage Test")
        git("config", "user.email", "test@example.invalid")
        (repo / "keep").write_text("unchanged")
        (repo / "remove").write_text("removed")
        (repo / "change").write_text("old")
        git("add", "-A")
        git("commit", "-qm", "base")
        key = "owner__repo"
        mirror = str(repo / ".git")
        base, _ = remote.ensure_tree(mirror, key, git("rev-parse", "HEAD"))
        (repo / "remove").unlink()
        (repo / "change").write_text("new")
        os.symlink("keep", repo / "add")
        git("add", "-A")
        git("commit", "-qm", "target")
        folder = self.root / "trees" / key
        candidate = folder / "candidate"
        cp = ["/bin/cp", "-cRp"] if sys.platform == "darwin" else ["/bin/cp", "-Rp"]
        with mock.patch.object(remote, "clone_tree_cmd", return_value=cp), \
             mock.patch.object(remote, "overlay_log") as log:
            cloned = remote.clone_base_tree(mirror, git("rev-parse", "HEAD"), str(folder),
                                            str(candidate), str(folder / "candidate.index"))
            self.assertTrue(cloned, log.call_args)
        self.assertEqual(sorted(path.name for path in candidate.iterdir()), ["add", "change", "keep"])
        self.assertEqual((candidate / "change").read_text(), "new")
        self.assertEqual((candidate / "keep").read_text(), "unchanged")
        self.assertEqual(os.readlink(candidate / "add"), "keep")
        self.assertEqual((Path(base) / "change").read_text(), "old")
