"""Retention cannot race a deployment or retire evidence, fresh files or a live release."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'router'))
import cleanup
import release_cleanup as rc


class ReleaseRetention(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name) / 'repo'
        self.repo = Path(self.tmp.name) / 'git'
        subprocess.run(['git', 'init', '--bare', str(self.repo)], capture_output=True, check=True)
        blob = self.git(['hash-object', '-w', '--stdin'], 'original source\n')
        self.tree = self.git(['mktree'], '100644 blob ' + blob + '\trouter.py\n')
        (self.base / 'releases').mkdir(parents=True)
        self.now = time.time()
        self.releases = [self.release(n, 72 - n) for n in range(6)]
        (self.base / 'current').symlink_to('releases/' + self.releases[0].name)
        (self.base / 'previous').symlink_to('releases/' + self.releases[1].name)
        self.rule = {'keep': 2, 'min_age_h': 24}
        p = mock.patch.object(rc, 'contains_mount', return_value=False)
        p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(rc, 'copy_has_process', return_value=False)
        p.start(); self.addCleanup(p.stop)

    def git(self, args, data=None):
        return subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=CI', '-c',
                               'user.email=ci@example.invalid'] + args, input=data, text=True,
                              capture_output=True, check=True).stdout.strip()

    def release(self, n, age):
        commit = self.git(['commit-tree', self.tree, '-m', 'release ' + str(n)])
        path = self.base / 'releases' / commit
        path.mkdir()
        (path / 'DEPLOY.json').write_text(json.dumps({'commit': path.name, 'live_hash': 'a' * 64}))
        (path / 'router.py').write_text('original source\n')
        self.age(path, age)
        return path

    def age(self, path, hours):
        when = self.now - hours * 3600
        for p in [*path.rglob('*'), path]:
            os.utime(p, (when, when), follow_symlinks=False)

    def run_pass(self, dry=False):
        return rc.clean_releases(str(self.base), str(self.repo), self.rule, dry, self.now)

    def test_retains_pointers_and_newest_and_removes_only_rebuildable_installs(self):
        result = self.run_pass()
        self.assertEqual(result['errors'], [])
        self.assertEqual({r['commit'] for r in result['deleted']}, {p.name for p in self.releases[2:4]})
        for row in result['deleted']:
            self.assertEqual(self.git(['show', row['commit'] + ':router.py']), 'original source')
            self.assertFalse((self.base / 'releases' / row['commit']).exists())
        for p in self.releases[:2] + self.releases[4:]:
            self.assertTrue(p.is_dir())
        self.assertEqual(self.run_pass()['deleted'], [])

    def test_dry_run_removes_nothing(self):
        self.assertEqual(len(self.run_pass(True)['deleted']), 2)
        self.assertTrue(all(p.exists() for p in self.releases))

    def test_writer_lock_prevents_any_retirement(self):
        with (self.base / 'deploy.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.run_pass()['skipped'], 'deploy writer active')
        self.assertTrue(all(p.exists() for p in self.releases))

    def test_lock_held_by_another_process_prevents_retirement_until_released(self):
        holder = subprocess.Popen(
            [sys.executable, '-c', 'import fcntl, sys\nf = open(sys.argv[1], "a")\nfcntl.flock(f, fcntl.LOCK_EX)\n'
             'print("held", flush=True)\nsys.stdin.read()', str(self.base / 'deploy.lock')],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), 'held')
            self.assertEqual(self.run_pass()['skipped'], 'deploy writer active')
            self.assertTrue(all(p.exists() for p in self.releases))
        finally:
            holder.stdin.close()
            holder.wait(10)
            holder.stdout.close()
        self.assertEqual(len(self.run_pass()['deleted']), 2)

    def test_idle_deploy_lock_file_allows_retirement(self):
        lock = self.base / 'deploy.lock'
        lock.touch()
        os.utime(lock, (self.now - 30 * 86400, self.now - 30 * 86400))
        result = self.run_pass()
        self.assertNotIn('skipped', result)
        self.assertEqual({r['commit'] for r in result['deleted']}, {p.name for p in self.releases[2:4]})
        self.assertTrue(lock.exists())

    def test_fail_closed_on_missing_or_external_rollback(self):
        (self.base / 'previous').unlink()
        self.assertTrue(self.run_pass()['errors'])
        (self.base / 'previous').symlink_to(self.tmp.name)
        self.assertTrue(self.run_pass()['errors'])
        self.assertTrue(all(p.exists() for p in self.releases))

    def test_keeps_live_unknown_evidence_and_deep_recent_files(self):
        for name in ['KEEP', 'results', 'proofs', '.git']:
            with self.subTest(name=name):
                p = self.releases[2]
                (p / name).mkdir()
                self.age(p, 70)
                self.assertNotIn(p.name, [r['commit'] for r in self.run_pass(True)['deleted']])
                (p / name).rmdir()
        p = self.releases[2]
        (p / 'nested').mkdir()
        (p / 'nested' / 'fresh').write_text('live')
        self.assertNotIn(p.name, [r['commit'] for r in self.run_pass(True)['deleted']])
        with mock.patch.object(rc, 'copy_has_process', return_value=True):
            self.assertEqual(self.run_pass()['deleted'], [])
        with mock.patch.object(rc, 'contains_mount', return_value=True):
            self.assertEqual(self.run_pass()['deleted'], [])

    def test_unknown_manifest_and_linked_store_are_preserved(self):
        (self.releases[2] / 'DEPLOY.json').write_text('{}')
        self.age(self.releases[2], 70)
        self.assertNotIn(self.releases[2].name, [r['commit'] for r in self.run_pass()['deleted']])
        other = Path(self.tmp.name) / 'other'
        other.mkdir()
        os.rename(self.base / 'releases', other / 'releases')
        (self.base / 'releases').symlink_to(other / 'releases')
        self.assertIn('linked', self.run_pass()['skipped'])

    def test_absent_source_commit_is_retained(self):
        self.repo = Path(self.tmp.name) / 'empty-git'
        subprocess.run(['git', 'init', '--bare', str(self.repo)], capture_output=True, check=True)
        result = self.run_pass()
        self.assertEqual(result['deleted'], [])
        self.assertTrue(all(p.exists() for p in self.releases))

    def test_named_evidence_and_invalid_pin_file_are_retained(self):
        self.rule['protected_commits'] = [self.releases[2].name]
        result = self.run_pass(True)
        self.assertNotIn(self.releases[2].name, [r['commit'] for r in result['deleted']])
        (self.base / 'release-evidence.json').write_text('["bad"]')
        result = self.run_pass()
        self.assertEqual(result['deleted'], [])
        self.assertTrue(result['errors'])

    def test_peer_removes_only_commits_verified_by_the_source_caller(self):
        result = rc.clean_releases(str(self.base), str(self.repo), self.rule, now=self.now, verified_commits=[])
        self.assertEqual(result['deleted'], [])
        result = rc.clean_releases(str(self.base), str(self.repo), self.rule, now=self.now,
                                   verified_commits=[self.releases[2].name])
        self.assertEqual([r['commit'] for r in result['deleted']], [self.releases[2].name])
        self.assertTrue(self.releases[3].exists())

    def test_source_caller_uses_git_objects_in_its_own_repo(self):
        self.git(['update-ref', 'refs/heads/source', self.releases[2].name])
        self.assertIn(self.releases[2].name, rc.known_commits(str(self.repo)))

    def test_standard_runtime_link_is_unlinked_without_touching_cache(self):
        cache = self.base.parent / 'compute-router' / 'toolchain' / 'cache'
        cache.mkdir(parents=True)
        (cache / 'keep').write_text('shared cache stays')
        link = self.releases[2] / 'router' / 'toolchain' / 'cache'
        link.parent.mkdir(parents=True)
        link.symlink_to(cache.resolve())
        self.age(self.releases[2], 70)
        result = self.run_pass()
        self.assertIn(self.releases[2].name, [r['commit'] for r in result['deleted']])
        self.assertEqual((cache / 'keep').read_text(), 'shared cache stays')

    def test_unknown_cache_link_target_is_retained(self):
        cache = Path(self.tmp.name) / 'owner-data'
        cache.mkdir()
        link = self.releases[2] / 'router' / 'toolchain' / 'cache'
        link.parent.mkdir(parents=True)
        link.symlink_to(cache.resolve())
        self.age(self.releases[2], 70)
        result = self.run_pass()
        self.assertNotIn(self.releases[2].name, [r['commit'] for r in result['deleted']])
        self.assertTrue(cache.exists())

    def test_links_tracked_inside_the_release_are_retired_with_it(self):
        release = self.releases[2]
        (release / '.agents' / 'skills' / 'verify').mkdir(parents=True)
        (release / '.claude' / 'skills').mkdir(parents=True)
        (release / '.claude' / 'skills' / 'verify').symlink_to('../../.agents/skills/verify')
        (release / 'units').mkdir()
        (release / 'units' / 'capture.conf').write_text('[Service]\n')
        (release / 'units' / 'drop.conf').symlink_to('capture.conf')
        self.age(release, 70)
        result = self.run_pass()
        self.assertIn(release.name, [r['commit'] for r in result['deleted']])
        self.assertFalse(release.exists())

    def test_links_that_leave_the_release_keep_it(self):
        outside = Path(self.tmp.name) / 'owner-data'
        outside.mkdir()
        (outside / 'keep').write_text('owner data\n')
        for name, target in (('escape', '../../../owner-data'), ('absolute', str(outside))):
            with self.subTest(name=name):
                link = self.releases[2] / name
                link.symlink_to(target)
                self.age(self.releases[2], 70)
                self.assertNotIn(self.releases[2].name, [r['commit'] for r in self.run_pass(True)['deleted']])
                link.unlink()
        self.assertEqual((outside / 'keep').read_text(), 'owner data\n')

    def test_a_chain_of_links_that_leaves_the_release_keeps_it(self):
        outside = Path(self.tmp.name) / 'outside'
        outside.mkdir()
        deep = self.releases[2] / 'a' / 'b' / 'c' / 'd'
        deep.mkdir(parents=True)
        (deep / 'x').symlink_to('../../../../q')
        (deep / 'chain').symlink_to('x/../../../../outside')
        self.age(self.releases[2], 70)
        self.assertNotIn(self.releases[2].name, [r['commit'] for r in self.run_pass(True)['deleted']])

    def test_second_process_check_catches_new_holder(self):
        with mock.patch.object(rc, 'copy_has_process', side_effect=[False, True, False, True]):
            result = self.run_pass()
        self.assertEqual(result['deleted'], [])
        self.assertTrue(all(p.exists() for p in self.releases))


class CallerReleaseStore(unittest.TestCase):
    """The hourly pass retires the caller's own installed releases even when the caller runs no CI jobs."""

    def run_main(self, machines, *flags):
        cfg = {'machines': machines, 'never_use_hosts': ['caller'],
               'cleanup': {'router_releases': {'keep': 2, 'min_age_h': 24}}}
        stores = []

        def clean(base, repo, rule, dry):
            stores.append(base)
            return {'kind': 'router-releases', 'dry': dry, 'deleted': [], 'kept': [], 'errors': []}
        host = {'host': 'peer', 'deleted': [], 'errors': [], 'df_free_gb_before': 1, 'df_free_gb_after': 1}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.multiple(cleanup.heavy, load_cfg=mock.Mock(return_value=cfg), DATA=os.path.join(tmp, 'share', 'compute-router'), REAL_HOME=tmp,
                                    LOG=os.path.join(tmp, 'jobs.log'), TIMING_LOG=os.path.join(tmp, 'jobs-timing.log'),
                                    AGENT_HOME_HOST='caller', LEGACY_OWNER='legacy',
                                    caller_name=mock.Mock(return_value='caller')), \
                mock.patch.object(cleanup, 'LOG', os.path.join(tmp, 'cleanup.log')), \
                mock.patch.object(cleanup, 'STAMP', os.path.join(tmp, 'stamp-%s')), \
                mock.patch.object(rc, 'clean_releases', side_effect=clean), \
                mock.patch.object(cleanup, 'clean_host', return_value=host), \
                mock.patch.object(cleanup, 'release_lane_held', return_value=False), \
                mock.patch.object(cleanup, 'pro_busy', return_value=set()), \
                mock.patch.multiple(cleanup, maintain_ownership=mock.DEFAULT, log_sysv_shm=mock.DEFAULT,
                                    log_fstrim=mock.DEFAULT, known_sources=mock.Mock(return_value={})), \
                mock.patch.object(cleanup.heavy, 'mirror_refresh', return_value=[]), \
                mock.patch.object(sys, 'argv', ['cleanup.py', '--json', *flags]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            cleanup.main()
            expected = os.path.join(tmp, '.local/share/compute-router-repo')
        return [store == expected for store in stores], json.loads(out.getvalue())

    def test_caller_outside_the_ci_machines_still_cleans_its_releases(self):
        stores, results = self.run_main({'peer': {'backend': 'ssh'}})
        self.assertEqual(stores, [True])
        self.assertEqual([r['host'] for r in results if r.get('kind') == 'router-releases'], ['caller'])

    def test_named_peer_host_leaves_the_caller_store_alone(self):
        stores, _ = self.run_main({'peer': {'backend': 'ssh'}}, '--host', 'peer')
        self.assertEqual(stores, [])


if __name__ == '__main__':
    unittest.main()
