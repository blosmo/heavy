"""deploy.py --unenroll-section NAME: one section's live links become regular files and the section leaves the
enrolled list; a second run is a no-op. A host runs it before a release drops the section, as it did for watcher and
actions-agent: a host that still names them is refused, and a rollback to a release that covers them still works."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

import test_deploy

deploy, A, B = test_deploy.deploy, test_deploy.A, test_deploy.B
COMMIT_FILES, SECTION_FILES = test_deploy.COMMIT_FILES, test_deploy.SECTION_FILES
OLD_FILES = {'watcher/launchd-watch.mjs': 'watch\n', 'actions-agent/agent.mjs': 'agent\n',
             deploy.RETIREMENTS: json.dumps(['watcher/dry-compare.mjs', 'actions-agent/VERSION'])}


class UnenrollSection(unittest.TestCase):
    # the helpers of test_deploy's fixture, without its tests (a module-level alias would run them twice)
    (make_commit, managed, git, archive, cli, path, replace_with_regular, assert_enrolled, backups,
     assert_section_regular, enroll_section) = (getattr(test_deploy.LifecycleTest, name) for name in (
        'make_commit', 'managed', 'git', 'archive', 'cli', 'path', 'replace_with_regular', 'assert_enrolled', 'backups',
        'assert_section_regular', 'enroll_section'))

    def setUp(self):
        test_deploy.LifecycleTest.setUp(self)
        self.addCleanup(self.tmp.cleanup)

    def test_unenroll_section_copies_its_links_keeps_the_others_and_can_be_rerun(self):
        self.assertEqual(self.cli('--enroll'), 0)
        self.enroll_section()
        state = self.live['pipeline'] / 'state.json'
        state.write_text('owner state')
        self.replace_with_regular(SECTION_FILES[1], COMMIT_FILES[SECTION_FILES[1]])
        with patch.object(deploy, 'controller_refusal', return_value='not the controller'):
            self.assertEqual(self.cli('--unenroll-section', 'pipeline'), 0)
        self.assertIn('unenrolled 1 files of section pipeline from release ' + A, self.out)
        self.assertIn('already a regular file, left alone: ' + SECTION_FILES[1], self.out)
        self.assert_section_regular(A)
        self.assertEqual(state.read_text(), 'owner state')
        self.assertEqual(deploy.enrolled(self.base), ['router', 'config'])
        self.assert_enrolled(A)
        self.assertEqual(self.cli('--unenroll-section', 'pipeline'), 0)
        self.assertIn('section pipeline is not enrolled; nothing to do', self.out)
        self.make_commit(B, {'router/heavy.py': 'print("heavy b")\n', SECTION_FILES[0]: 'print("b")\n'})
        self.head = B
        self.assertEqual(self.cli(), 0)
        self.assert_enrolled(B)
        self.assert_section_regular(A)
        self.assertEqual(self.cli('--status'), 0)
        self.assertIn('not enrolled: pipeline', self.out)

    def test_unenroll_section_refusals_change_nothing(self):
        for argv, message in ((['nothing'], "invalid choice: 'nothing'"), (['router'], "invalid choice: 'router'"),
                              (['config'], "invalid choice: 'config'"),
                              (['pipeline', '--dry-run'], '--dry-run works with a deploy, --enroll or --enroll-section only')):
            error = io.StringIO()
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(error):
                self.cli('--unenroll-section', *argv)
            self.assertIn(message, error.getvalue())
        self.assertEqual(self.cli('--enroll'), 0)
        self.enroll_section()
        self.path(SECTION_FILES[0]).unlink()
        self.path(SECTION_FILES[0]).symlink_to(self.base / 'releases' / A / SECTION_FILES[0])
        with self.assertRaisesRegex(deploy.DeployError, 'cannot unenroll; fix these live paths first: '
                                    + SECTION_FILES[0] + ' \\(link to another target'):
            self.cli('--unenroll-section', 'pipeline')
        self.assertEqual(deploy.enrolled(self.base), ['router', 'config', 'pipeline'])
        self.assertTrue(self.path(SECTION_FILES[1]).is_symlink())

    def test_a_host_that_still_enrolls_a_dropped_section_is_refused_with_the_fix(self):
        self.assertEqual(self.cli('--enroll'), 0)
        (self.base / 'enrolled-sections.json').write_text(json.dumps(['router', 'config', 'watcher']))
        self.make_commit(B, {'router/heavy.py': 'print("heavy b")\n'})
        self.head = B
        with self.assertRaisesRegex(deploy.DeployError, 'section watcher is no longer deployed; first run '
                                    + str(self.base / 'current/deploy.py') + ' --unenroll-section watcher'):
            self.cli()
        self.assertEqual(deploy.current_commit(self.base), A)

    def test_rollback_to_a_release_that_covers_the_dropped_sections(self):
        self.make_commit(A, OLD_FILES)
        self.assertEqual(self.cli('--enroll'), 0)
        release = self.base / 'releases' / A
        sections = ['router', 'config', 'watcher', 'actions-agent', 'pipeline']
        with patch.object(deploy, 'BASE', self.base), patch.object(deploy, 'SECTIONS', self.live):
            live_hash = deploy.sections_hash(release, deploy.release_links(), sections)
        (release / 'DEPLOY.json').write_text(json.dumps({'commit': A, 'live_hash': live_hash, 'sections': sections},
                                                        sort_keys=True) + '\n')
        self.make_commit(B, {'router/heavy.py': 'print("heavy b")\n'})
        self.head = B
        self.assertEqual(self.cli(), 0)
        self.assert_enrolled(B)
        self.assertEqual(self.cli('--rollback'), 0)
        self.assert_enrolled(A)


if __name__ == '__main__':
    unittest.main()
