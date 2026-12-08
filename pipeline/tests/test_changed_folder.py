"""A `changed` glob names a folder's contents and the folder itself: git reports a gitlink bump only as the folder."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from engine import plans

CHECK = {'seconds': 1}


def cfg(changed, docs_only=None):
    return {'project': 'p', 'repo': {'docsOnly': docs_only or []},
            'gate': {'budgetSeconds': 900, 'landingSeconds': 1800, 'checks': [
                {'id': 'core', 'when': 'always', **CHECK},
                {'id': 'vendor', 'when': {'changed': changed}, **CHECK}]}}


def ids(config, paths):
    return sorted(step['id'] for step in plans.gate(config, paths)['steps'])


class FolderItself(unittest.TestCase):
    def test_a_folder_glob_matches_a_change_of_the_folder_itself(self):
        for glob in ('vendor/lib/**', 'vendor/lib/', 'vendor/**'):
            with self.subTest(glob=glob):
                self.assertTrue(plans.when_applies({'changed': [glob]}, ['vendor/lib']))

    def test_it_does_not_widen_to_siblings_or_file_globs(self):
        for glob in ('vendor/lib/**', 'vendor/lib/*.js', 'vendor/lib/*'):
            self.assertFalse(plans.when_applies({'changed': [glob]}, ['vendor/library', 'vendor/li']), glob)
        self.assertFalse(plans.when_applies({'changed': ['vendor/lib/*.js']}, ['vendor/lib']))

    def test_docs_only_is_not_widened(self):
        config = cfg(['x/**'], docs_only=['docs/**'])
        self.assertFalse(plans.docs_only(config, ['docs']), 'the folder itself is not a docs file')
        self.assertTrue(plans.docs_only(config, ['docs/a.md']))
        self.assertFalse(plans.gate(config, ['docs'])['docsOnly'])

    def test_a_real_gitlink_bump_selects_the_vendor_check(self):
        env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@x', 'GIT_COMMITTER_NAME': 't',
               'GIT_COMMITTER_EMAIL': 't@x', 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_SYSTEM': os.devnull}
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.run(['git', '-C', tmp, *args], check=True, capture_output=True, env=env).stdout
            git('init', '-q')
            for sha in ('1' * 40, '2' * 40):
                git('update-index', '--add', '--cacheinfo', f'160000,{sha},vendor/lib')
                git('commit', '-q', '--allow-empty', '-m', sha[:1])
            out = git('diff-tree', '--name-only', '--no-renames', '-r', '-z', 'HEAD~1', 'HEAD')
            paths = os.fsdecode(out).split('\0')[:-1]
        self.assertEqual(paths, ['vendor/lib'])
        self.assertEqual(ids(cfg(['vendor/lib/**']), paths), ['core', 'vendor'])
        self.assertEqual(ids(cfg(['docs/**']), paths), ['core'])


if __name__ == '__main__':
    unittest.main()
