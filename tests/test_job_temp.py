"""Ended jobs must not leave scratch on a host; unknown and busy trees stay."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'router' / 'remote'))
import cr_remote as remote
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


class JobTemp(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.now = time.time()

    def old(self, path):
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                os.utime(Path(root) / name, (self.now - 90000,) * 2, follow_symlinks=False)
            os.utime(root, (self.now - 90000,) * 2)
        return path

    def legacy(self, name='tmp.0123456789'):
        job = self.base / name / 'job'
        (job / 'scripts').mkdir(parents=True)
        (job / 'scripts/check-fix-guard.mjs').write_text('')
        (job / '.fix-objects').mkdir()
        (job / '.proof-trees').mkdir()
        (job / 'package.json').write_text(json.dumps(dict(name=remote.SITE['fix_guard']['package'])))
        (job / 'input.json').write_text(json.dumps(dict(base='a' * 40, commits=[], parents={}, candidates={}, pack='trees.pack')))
        (job / 'node_modules').mkdir()
        (job / 'node_modules/data').write_bytes(b'x' * 100)
        return self.old(job)

    def reap(self, **kwargs):
        return remote.reap_job_temp(set(), now=self.now, bases={str(self.base)}, **kwargs)

    def test_legacy_removed_but_outer_and_unknown_data_stay(self):
        job = self.legacy()
        other = job.parent / 'owner-original'
        other.write_text('keep')
        unknown = self.base / 'tmp.ABCDEFGHIJ/job'
        unknown.mkdir(parents=True)
        self.old(unknown)
        with mock.patch.object(remote, 'copy_has_process', return_value=False), mock.patch.object(remote, 'contains_mount', return_value=False):
            result = self.reap()
        self.assertEqual([row['path'] for row in result['deleted']], [str(job)])
        self.assertFalse(job.exists())
        self.assertEqual(other.read_text(), 'keep')
        self.assertTrue(unknown.exists())

    def test_young_busy_mount_and_dry_run_stay(self):
        job = self.legacy()
        with mock.patch.object(remote, 'copy_has_process', return_value=False), mock.patch.object(remote, 'contains_mount', return_value=False):
            self.assertEqual(len(self.reap(dry=True)['deleted']), 1)
            self.assertTrue(job.exists())
            os.utime(job / 'input.json', (self.now,) * 2)
            self.assertEqual(self.reap()['deleted'], [])
        self.old(job)
        for busy, mount in ((True, False), (False, True)):
            with mock.patch.object(remote, 'copy_has_process', return_value=busy), mock.patch.object(remote, 'contains_mount', return_value=mount):
                self.assertEqual(self.reap()['deleted'], [])
                self.assertTrue(job.exists())

    def test_symlink_and_malformed_ownership_stay(self):
        job = self.legacy()
        (job / 'input.json').write_text('{}')
        self.old(job)
        target = self.base / 'original'
        target.mkdir()
        (self.base / 'tmp.ZYXWVUTSRQ').symlink_to(target, target_is_directory=True)
        (target / 'job').mkdir()
        with mock.patch.object(remote, 'copy_has_process', return_value=False):
            self.assertEqual(self.reap()['deleted'], [])
        self.assertTrue(job.exists())
        self.assertTrue((target / 'job').exists())

    def test_non_object_metadata_stays_without_stopping_the_sweep(self):
        job = self.legacy()
        (job / 'input.json').write_text('[]')
        self.old(job)
        self.assertEqual(self.reap()['deleted'], [])
        self.assertTrue(job.exists())

    def test_failed_lsof_keeps_everything(self):
        job = self.legacy()
        with mock.patch.object(remote, 'lsof_user_rows', return_value=None):
            self.assertEqual(self.reap()['deleted'], [])
        self.assertTrue(job.exists())

    def test_process_appearing_during_measurement_keeps_tree(self):
        job = self.legacy()
        with mock.patch.object(remote, 'copy_has_process', side_effect=[False, True]), mock.patch.object(remote, 'contains_mount', return_value=False):
            self.assertEqual(self.reap()['deleted'], [])
        self.assertTrue(job.exists())

    def test_open_file_outside_cwd_keeps_tree(self):
        job = self.legacy()
        with mock.patch.object(remote, 'lsof_user_rows', return_value=[(123, str(job / 'node_modules/data'))]):
            self.assertEqual(self.reap()['deleted'], [])
        self.assertTrue(job.exists())

    def test_fallback_end_cleans_success_failure_cancel_timeout(self):
        for outcome in (0, 1, 130, 124):
            with self.subTest(outcome=outcome), mock.patch.object(remote, 'SHORT_TMP_BASE', str(self.base)):
                def run(context):
                    context['temporary'] = remote.begin_job_temp('20260101125606-ccea')
                    Path(context['temporary'].name, 'payload').write_text('scratch')
                    raise SystemExit(outcome)
                with mock.patch.object(remote, 'run_job', side_effect=run), self.assertRaises(SystemExit) as result:
                    remote.cmd_run()
                self.assertEqual(result.exception.code, outcome)
                self.assertEqual(list(self.base.iterdir()), [])

    def test_killed_runner_swept_after_24h_but_live_job_stays(self):
        script = ('import sys,time;sys.path.insert(0,sys.argv[1]);import cr_remote as r;'
                  'r.SHORT_TMP_BASE=sys.argv[2];t=r.begin_job_temp("20260101125606-ccea");'
                  'print(t.name,flush=True);time.sleep(60)')
        child = subprocess.Popen([sys.executable, '-c', script, str(Path(remote.__file__).parent), str(self.base)], stdout=subprocess.PIPE, text=True)
        try:
            path = Path(child.stdout.readline().strip())
            child.kill()
            child.wait(timeout=5)
            self.old(path)
            with mock.patch.object(remote, 'copy_has_process', return_value=False), mock.patch.object(remote, 'contains_mount', return_value=False):
                self.assertEqual(remote.reap_job_temp({'20260101125606-ccea'}, now=self.now, bases={str(self.base)})['deleted'], [])
                self.assertTrue(path.exists())
                self.assertEqual(len(self.reap()['deleted']), 1)
                self.assertFalse(path.exists())
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            child.stdout.close()

class DrainedHost(unittest.TestCase):
    def test_drained_mac_runs_only_temp_sweep(self):
        import contextlib
        import io
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'router'))
        import cleanup
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data = Path(temp.name, 'share', 'compute-router')
        data.mkdir(parents=True)
        with mock.patch.multiple(cleanup.heavy, REAL_HOME=temp.name, DATA=str(data), LOG=str(data / 'jobs.log'),
                                 TIMING_LOG=str(data / 'jobs-timing.log')), \
                mock.patch.multiple(cleanup, LOG=str(data / 'cleanup.log'), STAMP=str(data / 'cleanup-last-%s')), \
                mock.patch.object(cleanup.heavy, 'load_cfg', return_value=dict(machines={T('{laptop}'): dict(backend='ssh')}, never_use_hosts=[T('{laptop}')])), \
                mock.patch.object(cleanup, 'clean_host', return_value=dict(deleted=[])) as clean, \
                mock.patch.object(cleanup, 'maintain_ownership') as maintain, \
                mock.patch.object(cleanup, 'known_sources') as sources, \
                mock.patch.object(sys, 'argv', ['cleanup.py', '--json']), \
                contextlib.redirect_stdout(io.StringIO()):
            cleanup.main()
            clean.assert_called_once_with(T('{laptop}'), mock.ANY, False, {}, set(), {}, job_temp_only=True)
            maintain.assert_not_called()
            sources.assert_not_called()

    def test_temp_only_remote_never_enters_general_cleanup(self):
        import io
        import contextlib
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(remote, 'BASE', temp), \
                mock.patch.object(remote, 'ensure_dirs'), \
                mock.patch.object(remote, 'free_gb', return_value=10), \
                mock.patch.object(remote, 'running_jobs', return_value=[dict(job='active')]), \
                mock.patch.object(remote, 'reap_job_temp', return_value=dict(deleted=[], errors=[], kept_busy=[])) as reap, \
                mock.patch.object(remote, 'claimed_copies') as claims, \
                mock.patch.object(sys, 'stdin', io.StringIO('{"job_temp_only":true}')), \
                contextlib.redirect_stdout(io.StringIO()):
            remote.cmd_cleanup()
            reap.assert_called_once_with({'active'}, False, mock.ANY)
            claims.assert_not_called()


if __name__ == '__main__':
    unittest.main()
