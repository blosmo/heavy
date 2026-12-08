"""Only a verified later run or landing can shorten failed output retention."""
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
import failed_outputs
import heavy
from remote import cr_remote as remote
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


class FailedOutputs(unittest.TestCase):
    failure = "20260101114237-8e03"
    rerun = "20260101221619-9dc7"
    old = "20260101121122-bba5"

    def test_same_attempt_and_same_run_replays(self):
        worktree = "/agents/jobs/task-42"
        common = dict(command_ended=True, task="verify", repo="owner__repo", worktree=worktree,
                      root_job=self.failure, output_rerun_key="1"*64)
        failure = dict(common, job=self.failure, host=T("{mini3}"), finished_at=7200,
                       command_exit=1, exit=1, copy_back={"ok": False})
        rerun = dict(common, job=self.rerun, host=T("{mini1}"), finished_at=8400,
                     command_exit=0, exit=0, copy_back={"ok": True})
        older = dict(rerun, job=self.old, finished_at=7100)
        authority = mock.Mock(return_value=[])
        task_of = mock.Mock(return_value=None)
        cases = (
            (rerun, 9299, False),
            (rerun, 9300, True),
            (dict(rerun, root_job=self.rerun), 9300, True),
            (dict(rerun, root_job=self.rerun, output_rerun_key="2"*64), 9300, False),
            (dict(rerun, copy_back={"ok": False}), 9300, False),
        )
        for candidate, now, released in cases:
            with self.subTest(candidate=candidate, now=now):
                result = failed_outputs.eligible([failure, older, candidate], (T("{mini3}"),), now, task_of, authority)
                self.assertEqual(bool(result), released)
                if released:
                    self.assertEqual(result[T("{mini3}")][0]["witness"], self.rerun)

    def test_landing_milestone_must_follow_failure_and_ttl(self):
        failure = dict(job=self.failure, host=T("{mini3}"), worktree="/agents/jobs/task-42/rebind", command_ended=True,
                       command_exit=1, copy_back={"ok": False}, finished_at=7200)
        authority = mock.Mock(return_value=[7000, 7500, 9000])
        task_of = mock.Mock(return_value=42)
        self.assertFalse(failed_outputs.eligible([failure], (T("{mini3}"),), 8399, task_of, authority))
        result = failed_outputs.eligible([failure], (T("{mini3}"),), 8400, task_of, authority)
        self.assertEqual(result[T("{mini3}")][0], dict(job=self.failure, exit=1, at=7500, kind="landed", witness="42"))
        authority.assert_called_with(42)
        self.assertFalse(failed_outputs.eligible([failure], (T("{mini3}"),), 8400, mock.Mock(return_value=None), authority))

    def test_cleanup_asks_the_site_agent_hooks(self):
        """A fake agent system: the site module of agent_hooks.module gives the task and its landing times."""
        import types
        import agent_hooks
        failure = dict(job=self.failure, host=T("{mini3}"), worktree="/agents/jobs/task-7", command_ended=True,
                       command_exit=1, copy_back={"ok": False}, finished_at=7200)
        hooks = types.ModuleType("fake_agent_hooks")
        hooks.task_of = lambda row, home: 7 if row["worktree"].startswith(home + "/agents/") or row["worktree"].startswith("/agents/") else None
        hooks.task_landed = mock.Mock(return_value=[7500])
        with mock.patch.dict(sys.modules, {"fake_agent_hooks": hooks}), \
                mock.patch.object(agent_hooks.site_config, "get", return_value="fake_agent_hooks"), \
                mock.patch.object(failed_outputs, "read_history", return_value=[failure]):
            failed_outputs.for_cleanup.cache_clear()
            result = failed_outputs.for_cleanup("log", "/home/ci", (T("{mini3}"),), 8400)
            failed_outputs.for_cleanup.cache_clear()
        self.assertEqual(result[T("{mini3}")][0]["kind"], "landed")
        hooks.task_landed.assert_called_once_with(7, "/home/ci")
        with mock.patch.object(agent_hooks.site_config, "get", return_value=""), \
                mock.patch.object(failed_outputs, "read_history", return_value=[failure]):
            failed_outputs.for_cleanup.cache_clear()
            self.assertEqual(failed_outputs.for_cleanup("log", "/home/ci", (T("{mini3}"),), 8400), {})
            failed_outputs.for_cleanup.cache_clear()
        with mock.patch.object(agent_hooks.site_config, "get", return_value=""):
            self.assertIsNone(agent_hooks.task_of(failure, "/home/ci"))
            self.assertEqual(agent_hooks.task_landed(7, "/home/ci"), [])
            with self.assertRaises(ImportError):
                agent_hooks.open_paths()

    def test_release_checks_terminal_state_exact_exit_ttl_and_lease(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as directory,              mock.patch.object(remote, "BASE", directory),              mock.patch.object(remote, "OVERLAY_DIR", str(Path(directory) / "overlay")),              mock.patch.object(remote, "running_jobs", return_value=[]),              mock.patch.object(remote, "contains_mount", return_value=False),              mock.patch.object(remote, "copy_in_use", return_value=False),              mock.patch.object(remote, "copy_has_process", return_value=False),              mock.patch.object(remote, "overlay_runner_gone", return_value=False) as lease,              mock.patch.object(remote, "overlay_release") as release:
            root = Path(directory)
            name = "ovl-" + self.failure
            (root / "wt" / name).mkdir(parents=True)
            (root / "owners").mkdir()
            detached = Path(remote.detached_dir(self.failure))
            detached.mkdir(parents=True)
            (detached / "exit").write_text("1\n")
            release.return_value = {"why": "fixture"}
            record = dict(job=self.failure, wt_name=name, state="finished", finished_at=now-2000,
                          copy_outputs_pending=True, outputs_saved=False)
            remote.save_storage(record)
            item = dict(job=self.failure, exit=1, at=now-901, kind="landed", witness="42")
            self.assertFalse(remote.dispose_failed_outputs([item], False, now)["deleted"])
            lease.return_value = True
            self.assertFalse(remote.dispose_failed_outputs([dict(item, exit=2)], False, now)["deleted"])
            self.assertFalse(remote.dispose_failed_outputs([dict(item, at=now-899)], False, now)["deleted"])
            release.assert_not_called()
            self.assertTrue(remote.dispose_failed_outputs([item], True, now)["deleted"])
            release.assert_called_once_with(name, "superseded failed outputs (landed 42)", True)
            self.assertTrue(remote.dispose_failed_outputs([item], False, now)["deleted"])
            stored = remote.json.loads(Path(remote.storage_path(self.failure)).read_text())
            self.assertFalse(stored["outputs_saved"])
            self.assertFalse(stored["copy_outputs_pending"])
            self.assertEqual(stored["output_disposition"]["witness"], "42")

    def test_admission_reserves_the_existing_write_allowance(self):
        routing = {"machines": {T("{mini3}"): {"storage_budget": {"warm_gib": 20}}, T("{linux1}"): {}},
                   "cleanup": {"mac_job_write_gib": 5}}
        self.assertEqual(heavy.host_disk_need(T("{mini3}"), routing, 0.5), 5)
        self.assertEqual(heavy.host_disk_need(T("{mini3}"), routing, 7), 7)
        self.assertEqual(heavy.host_disk_need(T("{linux1}"), routing, 0.5), 0.5)
