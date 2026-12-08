"""Tree cap must run despite stalled general cleanup and preserve readers from older runners."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'router/remote'), str(ROOT / 'router')]
import cr_remote as r
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


class TreeTrim(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.tree_root = self.base / 'trees'
        for name in ('trees', 'tmp', 'mirrors'):
            (self.base / name).mkdir()
        for patch in (mock.patch.object(r, 'BASE', str(self.base)),
                      mock.patch.object(r, 'TREES_DIR', str(self.tree_root)),
                      mock.patch.object(r, 'OVERLAY_LOG', str(self.base / 'overlay.jsonl')),
                      mock.patch.object(r, 'contains_mount', return_value=False),
                      mock.patch.object(r, 'lower_in_use', return_value=False)):
            patch.start()
            self.addCleanup(patch.stop)
        self.rule = dict(r.OVERLAY_DEFAULTS)

    def tree(self, digit, age=7200, key='k__r'):
        path = self.tree_root / key / (digit * 40)
        path.mkdir(parents=True)
        (path / 'source').write_text('original')
        stamp = Path(str(path) + '.used')
        stamp.touch()
        old = time.time() - age
        os.utime(stamp, (old, old))
        return path

    def test_old_runner_shared_mirror_lock_protects_tree(self):
        path = self.tree('a')
        lock = self.base / 'mirrors/k__r.git.lock'
        with lock.open('a') as lease:
            fcntl.flock(lease, fcntl.LOCK_SH)
            out = r.trim_overlay_trees(self.rule)
            self.assertEqual(out['trees_removed'], [])
            self.assertTrue(path.is_dir())
        self.assertEqual(r.trim_overlay_trees(self.rule)['trees_removed'], ['k__r/' + 'a' * 40])

    def test_cap_lru_dry_matches_real_and_free_bytes_are_statvfs(self):
        old = self.tree('a', age=60)
        new = self.tree('b', age=10)
        self.rule['trees_cap_gb'] = 1
        with mock.patch.object(r, 'du_bytes', return_value=2**30):
            dry = r.trim_overlay_trees(self.rule, dry=True)
            self.assertTrue(old.exists())
            real = r.trim_overlay_trees(self.rule)
        self.assertEqual(dry['trees_removed'], real['trees_removed'])
        self.assertEqual(real['trees_removed'], ['k__r/' + 'a' * 40])
        self.assertTrue(new.exists())
        self.assertIsInstance(real['free_bytes_before'], int)
        self.assertIsInstance(real['free_bytes_after'], int)

    def test_mount_and_symlink_are_kept(self):
        path = self.tree('a')
        with mock.patch.object(r, 'lower_in_use', return_value=True):
            self.assertEqual(r.trim_overlay_trees(self.rule)['trees_removed'], [])
        with mock.patch.object(r, 'contains_mount', return_value=True):
            self.assertEqual(r.trim_overlay_trees(self.rule)['trees_removed'], [])
        outside = self.base / 'owner-original'
        outside.mkdir()
        (self.tree_root / 'k__r' / ('b' * 40)).symlink_to(outside, target_is_directory=True)
        r.trim_overlay_trees(self.rule)
        self.assertTrue(outside.exists())
        self.assertFalse(path.exists())

    def test_darwin_trim_keeps_open_trees_and_scan_failures(self):
        path = self.tree('a')
        for scan in ([str(path / 'source')], None):
            with mock.patch.object(r, 'LINUX', False), mock.patch.object(r, 'process_copy_paths', return_value=scan):
                self.assertEqual(r.trim_overlay_trees(self.rule)['trees_removed'], [])
                self.assertTrue(path.is_dir())

    def test_abandoned_mac_tree_staging_is_counted_and_removed(self):
        key = self.tree_root / 'k__r'
        key.mkdir()
        dead = key / ('a' * 40 + '.part-98765')
        live = key / ('b' * 40 + '.part-98766')
        old = time.time() - 7200
        for part in (dead, live):
            part.mkdir()
            (part / 'payload').write_text('build stage')
            os.utime(part, (old, old))
        index = Path(str(dead) + '.index')
        index.touch()
        with mock.patch.object(r, 'LINUX', False), mock.patch.object(r, 'process_copy_paths', return_value=[]), \
                mock.patch.object(r, 'pid_alive', side_effect=lambda pid: pid == 98766):
            plan = r.trim_overlay_trees(self.rule, dry=True)
            self.assertTrue(dead.exists())
            result = r.trim_overlay_trees(self.rule)
        self.assertEqual(result['trees_removed'], [str(dead.relative_to(self.tree_root))])
        self.assertEqual(result['trees_removed'], plan['trees_removed'])
        self.assertGreater(result['staging_bytes_before'], result['staging_bytes_after'])
        self.assertFalse(index.exists())
        self.assertTrue(live.is_dir())

    def test_trim_command_ignores_general_cleanup_lock(self):
        self.tree('a')
        with (self.base / 'tmp/.cleanup-pass.lock').open('a') as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            output = io.StringIO()
            with mock.patch.object(r.sys, 'stdin', io.StringIO('{}')), mock.patch.object(r, 'ensure_dirs'), contextlib.redirect_stdout(output):
                r.cmd_trim_trees()
        self.assertEqual(len(json.loads(output.getvalue())['trees_removed']), 1)

    def test_periodic_tree_pass_runs_before_skipped_general_cleanup(self):
        import cleanup
        be = SimpleNamespace(base=str(self.base), host=T('{mini3}'), ssh_base=lambda: [],
                             runner_path=str(self.base / 'bin/cr_remote.py'),
                             remote_command=lambda action: '/usr/bin/python3 ' + str(self.base / 'bin/cr_remote.py') + ' ' + action,
                             _ssh=lambda *a, **k: SimpleNamespace(returncode=0, stdout='v'))
        calls = []
        def remote(argv, **kwargs):
            calls.append(argv[-1])
            result = {'trees_removed': ['one']} if argv[-1].endswith('trim-trees') else {'skipped': 'host cleanup already running'}
            return SimpleNamespace(returncode=0, stdout=json.dumps(result), stderr='')
        with mock.patch.object(cleanup.heavy, 'backend_for', return_value=be), \
                mock.patch.object(cleanup.heavy, 'runner_version', return_value='v'), \
                mock.patch.object(cleanup.heavy, 'caller_name', return_value=T('{linux1}')), \
                mock.patch.object(cleanup, 'remote_names', return_value={}), \
                mock.patch.object(cleanup.subprocess, 'run', side_effect=remote), \
                mock.patch.object(cleanup, 'LOG', str(self.base / 'cleanup.log')):
            out = cleanup.clean_host(T('{mini3}'), {'machines': {T('{mini3}'): {}}}, False, {}, set(), {})
        self.assertTrue(calls[0].endswith('trim-trees'))
        self.assertTrue(calls[1].endswith('cleanup'))
        self.assertEqual(out['trees']['trees_removed'], ['one'])
        self.assertEqual(json.loads((self.base / 'cleanup.log').read_text())['trees']['trees_removed'], ['one'])

    def test_general_cleanup_returns_after_trash_timeout(self):
        trash = self.base / 'tmp/trash-ended'
        trash.mkdir()
        (self.base / 'wt').mkdir()
        request = dict(reap_docker_stale=False, reap_orphans=False, reap_job_roots=False,
                       reap_job_scopes=False, reap_e2e=False, reap_nmcache=False, reap_job_temp=False)
        def run(argv, **kwargs):
            if argv[:2] == ['/bin/rm', '-rf']:
                self.assertEqual(kwargs['timeout'], 60)
                raise subprocess.TimeoutExpired(argv, 60)
            raise AssertionError(argv)
        output = io.StringIO()
        with mock.patch.object(r.sys, 'stdin', io.StringIO(json.dumps(request))), \
                mock.patch.object(r, 'ensure_dirs'), mock.patch.object(r, 'running_jobs', return_value=[]), \
                mock.patch.object(r, 'claimed_copies', return_value=set()), \
                mock.patch.object(r, 'process_copy_paths', return_value=[]), \
                mock.patch.object(r.subprocess, 'run', side_effect=run), contextlib.redirect_stdout(output):
            r.cmd_cleanup()
        self.assertTrue(any('Trash purge deferred' in e for e in json.loads(output.getvalue())['errors']))
        self.assertTrue(trash.exists())

    def test_interrupted_tree_removal_retires_atomically_and_retries(self):
        path = self.tree('a')
        def stalled(argv, **kwargs):
            self.assertEqual(kwargs['timeout'], 60)
            self.assertFalse(path.exists())
            raise subprocess.TimeoutExpired(argv, 60)
        with mock.patch.object(r, 'process_copy_paths', return_value=[]), \
                mock.patch.object(r.subprocess, 'run', side_effect=stalled):
            out = r.trim_overlay_trees(self.rule)
        self.assertEqual(len(out['errors']), 1)
        self.assertFalse(Path(str(path) + '.used').exists())
        retired = list(path.parent.glob(path.name + '.old-*'))
        self.assertEqual(len(retired), 1)
        self.assertEqual((retired[0] / 'source').read_text(), 'original')
        out = r.trim_overlay_trees(self.rule)
        self.assertEqual(out['errors'], [])
        self.assertFalse(retired[0].exists())

    def test_refreshed_tree_is_kept_after_scan(self):
        path = self.tree('a')
        def refresh(_):
            Path(str(path) + '.used').touch()
            return 4096
        with mock.patch.object(r, 'du_bytes', side_effect=refresh):
            self.assertEqual(r.trim_overlay_trees(self.rule)['trees_removed'], [])
        self.assertTrue(path.exists())


if __name__ == '__main__':
    unittest.main()
