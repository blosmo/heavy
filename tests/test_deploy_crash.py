"""A switch of deploy.py is one transaction: the pointer, the live links, the dashboard and the plugs move
together, and a process that dies at any filesystem mutation leaves a host that the next deploy.py run puts right."""
import contextlib
import functools
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

from deploy_sandbox import ARGS, NEW, NEW_FILES, OLD, FakeOutside, host, load_deploy, plug_files, write_tree

deploy = load_deploy('deploy_crash_under_test')
MUTATORS = ((os, 'replace'), (os, 'symlink'), (os, 'unlink'), (os, 'rename'), (Path, 'write_text'),
            (shutil, 'copy2'), (shutil, 'copytree'), (shutil, 'move'))
DIED = 77


def run_dying_at(k, action):
    """Fork; the child runs action and dies just before its k-th filesystem mutation, as SIGKILL or a power cut
    would end it: no except and no finally runs. -> (child exit code, mutations of a complete run)"""
    reader, writer = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(reader)
            seen = [0]

            def hook(real):
                def hooked(*args, **kwargs):
                    seen[0] += 1
                    if seen[0] == k:
                        os._exit(DIED)
                    return real(*args, **kwargs)
                return hooked
            for owner, name in MUTATORS:
                setattr(owner, name, hook(getattr(owner, name)))
            sys.stdout = sys.stderr = open(os.devnull, 'w')
            action()
            os.write(writer, b'%d' % seen[0])
            os._exit(0)
        finally:
            os._exit(1)
    os.close(writer)
    _, status = os.waitpid(pid, 0)
    with os.fdopen(reader) as pipe:
        return os.waitstatus_to_exitcode(status), int(pipe.read() or 0)


def next_run(box):
    """What every later deploy.py command does first: take the writer lock."""
    def locked():
        with deploy.writer_lock():
            pass
    box.run(locked)


class CrashTest(unittest.TestCase):
    def every_crash_point(self, prepare, action, start, target):
        # A process that dies keeps the page cache, so waiting for the disk changes nothing that this test sees.
        with host(deploy) as box, mock.patch.object(os, 'fsync', lambda handle: None):
            prepare(box)
            saved = box.root / 'saved-home'
            shutil.copytree(box.home, saved, symlinks=True)
            code, count = run_dying_at(0, action)
            self.assertEqual((code, box.state()), (0, target))
            self.assertGreater(count, 5)
            bad = []
            for k in range(1, count + 1):
                shutil.rmtree(box.home)
                shutil.copytree(saved, box.home, symlinks=True)
                self.assertEqual(run_dying_at(k, action)[0], DIED)
                died_in = box.state()
                next_run(box)
                state = box.state()
                if state == start:
                    box.run(action)
                    state = box.state()
                if state != target:
                    bad.append('mutation %d: died in %s; after the next run and the same command: %s' % (k, died_in, state))
            self.assertEqual(bad, [])

    def test_a_deploy_that_dies_at_any_mutation_is_put_right_by_the_next_run(self):
        self.every_crash_point(lambda box: box.enroll(), lambda: deploy.deploy(ARGS, NEW), 'OLD-OK', 'NEW-OK')

    def test_a_rollback_that_dies_at_any_mutation_is_put_right_by_the_next_run(self):
        def deployed(box):
            box.enroll()
            box.run(deploy.deploy, ARGS, NEW)
        self.every_crash_point(deployed, lambda: deploy.rollback(OLD), 'NEW-OK', 'OLD-OK')


class UnitsTest(unittest.TestCase):
    """The units that a switch moves: the plug drop-ins pin releases/<commit>. Factory follows observers-current."""

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.box = stack.enter_context(host(deploy))
        self.units, self.ctl = self.box.units, []
        stack.enter_context(mock.patch.object(deploy.PLUGS, 'HEALTH_S', 0.05))

    def release(self, commit, *plugs):
        files = plug_files(*plugs)
        files.update({'plugs/%s/run.py' % name: '# plug %s of %s\n' % (name, commit) for name in plugs})
        return write_tree(self.box.base / 'releases' / commit, files)

    def empty(self, commit):
        (self.box.base / 'releases' / commit).mkdir(parents=True)

    def plugs(self, sick=(), ctl=None):
        outside = type('Outside', (FakeOutside,), {'sick': sick})
        step = functools.partial(deploy.PLUGS.Step, outside=outside, ctl=ctl or (lambda *args, **kwargs: self.ctl.append(args)),
                                 running=lambda unit, name: None, sleep=lambda s: None, out=lambda *args: None)
        return mock.patch.object(deploy.PLUGS, 'Step', step)

    def switch(self, commit, previous):
        with deploy.switch_release(commit, previous, plugs=self.box.base / 'releases' / commit):
            pass

    def pinned(self, commit):
        return sorted(str(path.relative_to(self.units)) for path in self.units.rglob('*.conf') if commit in path.read_text())

    def test_a_failed_plug_takes_the_plugs_that_restarted_back_with_the_pointer(self):
        self.empty(OLD)
        self.release(NEW, 'a', 'b')
        deploy.set_pointer('current', OLD)
        with self.plugs(sick=('b',)), self.assertRaisesRegex(deploy.DeployError, 'plug b'):
            self.box.run(self.switch, NEW, OLD)
        self.assertEqual(deploy.current_commit(), OLD)
        self.assertEqual(self.pinned(NEW), [])
        self.assertEqual([name for name in ('a', 'b') if os.path.lexists(self.units / (name + '-plug.service'))], [],
                         'the old release registers no plug')

    def test_a_failed_plug_puts_the_units_of_the_old_release_back(self):
        self.release(OLD, 'a')
        self.release(NEW, 'a', 'b')
        with self.plugs():
            self.box.run(self.switch, OLD, None)
        on_old = self.pinned(OLD)
        self.assertEqual(on_old, ['a-plug.service.d/20-router-release.conf'])
        del self.ctl[:]
        with self.plugs(sick=('b',)), self.assertRaises(deploy.DeployError):
            self.box.run(self.switch, NEW, OLD)
        self.assertEqual((deploy.current_commit(), self.pinned(NEW), self.pinned(OLD)), (OLD, [], on_old))
        restarts = [args[1] for args in self.ctl if args[0] == 'restart']
        self.assertEqual(restarts[-1], 'a-plug.service', 'plug a restarts on the old release after plug b failed')

    def test_a_switch_that_fails_before_the_unit_step_leaves_the_units_alone(self):
        self.release(OLD, 'a')
        self.release(NEW, 'a')
        deploy.set_pointer('current', OLD)

        def fails_its_checks():
            with deploy.switch_release(NEW, OLD, plugs=self.box.base / 'releases' / NEW):
                raise deploy.DeployError('live differs')
        with self.plugs(), self.assertRaisesRegex(deploy.DeployError, 'live differs'):
            self.box.run(fails_its_checks)
        self.assertEqual((self.ctl, self.pinned(OLD), self.pinned(NEW)), ([], [], []),
                         'this host never ran the units of the old release, and the undo does not start them')

    def test_a_failed_plug_on_a_host_that_ran_no_units_leaves_it_with_no_units(self):
        self.release(OLD, 'a')
        self.release(NEW, 'a', 'b')
        deploy.set_pointer('current', OLD)
        with self.plugs(sick=('b',)), self.assertRaises(deploy.DeployError):
            self.box.run(self.switch, NEW, OLD)
        self.assertEqual((deploy.current_commit(), self.pinned(OLD), self.pinned(NEW)), (OLD, [], []))

    def test_a_plug_that_cannot_go_back_is_named_and_the_pointer_still_goes_back(self):
        self.release(OLD, 'a')
        self.release(NEW, 'a', 'b')
        with self.plugs():
            self.box.run(self.switch, OLD, None)

        def restart_fails_on_the_way_back(*args, **kwargs):
            if args == ('restart', 'a-plug.service') and deploy.current_commit() == OLD:
                raise deploy.PLUGS.PlugError('plug a did not start')
        with self.plugs(sick=('b',), ctl=restart_fails_on_the_way_back), \
                self.assertRaisesRegex(deploy.DeployError, 'NOT the units .*plug a did not start'):
            self.box.run(self.switch, NEW, OLD)
        self.assertEqual(deploy.current_commit(), OLD)
        self.assertFalse(os.path.lexists(deploy.journal_file()), 'a unit that cannot go back does not wedge the host')

    def test_an_undo_that_dies_in_the_plug_restore_is_finished_by_the_next_run(self):
        self.release(OLD, 'a')
        self.release(NEW, 'a', 'b')
        with self.plugs():
            self.box.run(self.switch, OLD, None)

        def dies_on_the_way_back(*args, **kwargs):
            if args == ('restart', 'a-plug.service') and deploy.current_commit() == OLD:
                os._exit(DIED)
        with self.plugs(sick=('b',), ctl=dies_on_the_way_back):
            self.assertEqual(run_dying_at(0, lambda: self.switch(NEW, OLD))[0], DIED)
        with self.plugs():
            next_run(self.box)
        self.assertIn(('restart', 'a-plug.service'), self.ctl)
        self.assertEqual((deploy.current_commit(), self.pinned(NEW)), (OLD, []))

    def test_a_switch_that_dies_in_the_plug_step_is_undone_by_the_next_run(self):
        self.empty(OLD)
        self.release(NEW, 'a', 'b')
        deploy.set_pointer('current', OLD)

        def dies_at_plug_b(*args, **kwargs):
            if args == ('restart', 'b-plug.service'):
                os._exit(DIED)
        with self.plugs(ctl=dies_at_plug_b):
            self.assertEqual(run_dying_at(0, lambda: self.switch(NEW, OLD))[0], DIED)
        self.assertEqual(deploy.current_commit(), NEW)
        self.assertNotEqual(self.pinned(NEW), [])
        with self.plugs():
            next_run(self.box)
        self.assertEqual((deploy.current_commit(), self.pinned(NEW)), (OLD, []))


class ReceiveTest(unittest.TestCase):
    def test_receive_installs_the_plugs_registered_for_the_receiving_host(self):
        with host(deploy) as box:
            tree = write_tree(box.base / 'incoming' / NEW, dict(NEW_FILES, **plug_files('a')))
            step = functools.partial(deploy.PLUGS.Step, outside=FakeOutside, ctl=lambda *args, **kwargs: None,
                                     running=lambda unit, name: None, sleep=lambda s: None, out=lambda *args: None)
            with mock.patch.object(deploy, 'REPO', tree), mock.patch.object(deploy.PLUGS, 'Step', step):
                self.assertEqual(box.run(deploy.receive, NEW, deploy.release_hash(tree)), 0)
            self.assertEqual(deploy.current_commit(), NEW)
            dropin = box.units / 'a-plug.service.d' / '20-router-release.conf'
            self.assertTrue(dropin.is_file(), 'the plug step ran on the receiving host')
            self.assertIn(str(box.base / 'releases' / NEW) + '/plugs/a/run.py', dropin.read_text())


if __name__ == '__main__':
    unittest.main()
