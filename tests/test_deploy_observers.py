"""deploy.py --only-observers: Factory and the watchers follow BASE/observers-current, never current."""
import fcntl
import importlib.util
import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('deploy', Path(__file__).resolve().parents[1] / 'deploy.py')
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

A, B, R = 'a' * 40, 'b' * 40, 'c' * 40
OBSERVER = '[Service]\nExecStart=/usr/bin/node %h/.local/share/compute-router-repo/observers-current/watcher/w.mjs\n'
KEYED = ('[Service]\nEnvironmentFile=-%t/keyed.env\n'
         'ExecStart=/usr/bin/node %h/.local/share/compute-router-repo/observers-current/watcher/k.mjs\n')
FACTORY = ('[Service]\nExecStart=/usr/bin/python3 -I -B '
           '%h/.local/share/compute-router-repo/observers-current/dashboard/factory/server.py\nEnvironment=PORT=43002\n')
GATE = '[Service]\nExecStart=/usr/bin/python3 %h/.local/share/compute-router-repo/current/gh-tools/pr_gate.py\n'


def tree(version):
    return {'systemd/goal.service': OBSERVER, 'systemd/keyed.service': KEYED,
            'systemd/ci-factory-dashboard.service': FACTORY, 'systemd/gate.service': GATE,
            'watcher/w.mjs': 'version %s\n' % version}


class ObserverDeploy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.base = self.home / deploy.BASE_REL
        self.trees = {A: tree('a'), B: tree('b')}
        self.green = {A, B}
        self.on_main = {A, B}
        self.systemctl = []
        self.failing = set()
        for name, value in (('HOME', self.home), ('BASE', self.base), ('archive', self.archive),
                            ('gate_state', lambda commit, context: 'success' if commit in self.green and context == deploy.GATE_CONTEXT
                             else 'failure'),
                            ('github_main_head', lambda: B), ('git', self.git), ('factory_health', lambda: None)):
            patcher = patch.object(deploy, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(deploy.subprocess, 'run', self.run_command)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.base / 'releases' / R).mkdir(parents=True)
        os.symlink('releases/' + R, self.base / 'current')
        self.units = self.home / '.config/systemd/user'
        self.units.mkdir(parents=True)

    def archive(self, commit, dest):
        dest.mkdir(mode=0o700)
        for rel, text in self.trees[commit].items():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            (dest / rel).write_text(text)

    def git(self, *args):
        if args[:2] == ('merge-base', '--is-ancestor'):
            if args[2] not in self.on_main:
                raise subprocess.CalledProcessError(1, args)
            return ''
        raise AssertionError('unexpected git call %r' % (args,))

    def run_command(self, argv, **kwargs):
        self.assertEqual(argv[:2], ['systemctl', '--user'])
        self.systemctl.append(' '.join(argv[2:]))
        if argv[2] == 'restart' and argv[3] in self.failing:
            self.failing.discard(argv[3])
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0)

    def link(self, *names):
        for name in names:
            os.symlink(self.base / 'observers-current/systemd' / name, self.units / name)

    def observers(self):
        return os.readlink(self.base / 'observers-current')

    def deploy(self, commit):
        out = io.StringIO()
        with redirect_stdout(out):
            deploy.deploy_observers(commit)
        return out.getvalue()

    def test_switch_moves_only_the_observer_pointer_while_the_router_writer_lock_is_held(self):
        with open(self.base / 'deploy.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.deploy(A)
            self.assertEqual(self.observers(), 'observer-releases/' + A)
            self.deploy(B)
        self.assertEqual(self.observers(), 'observer-releases/' + B)
        self.assertEqual(os.readlink(self.base / 'current'), 'releases/' + R)
        self.assertEqual(sorted(os.listdir(self.base / 'releases')), [R])
        self.assertEqual((self.base / 'observers-current/watcher/w.mjs').read_text(), 'version b\n')
        self.assertEqual(self.deploy(A).strip(), 'observers on %s (was %s)' % (A, B), 'a rollback is a deploy of A')

    def test_restarts_the_linked_observers_and_leaves_keyed_and_unlinked_units(self):
        self.link('goal.service', 'keyed.service', 'ci-factory-dashboard.service')
        os.symlink(self.base / 'current/systemd/gate.service', self.units / 'gate.service')
        with patch.object(deploy, 'factory_health') as health:
            out = self.deploy(A)
        self.assertEqual(self.systemctl, ['daemon-reload', 'restart ci-factory-dashboard.service',
                                          'restart goal.service', 'is-active --quiet goal.service'])
        health.assert_called_once_with()
        self.assertIn('keyed.service keeps its running release until a restart with its keys', out)
        self.assertIn('reload-watch.mjs --unit keyed.service', out)

    def test_an_observer_still_installed_as_a_copy_is_not_restarted(self):
        (self.units / 'goal.service').write_text(OBSERVER)
        self.deploy(A)
        self.assertEqual(self.systemctl, ['daemon-reload'])

    def test_a_failed_restart_puts_the_previous_observer_release_back(self):
        self.link('goal.service')
        self.deploy(A)
        self.failing = {'goal.service'}
        with self.assertRaisesRegex(deploy.DeployError, 'back on ' + A):
            self.deploy(B)
        self.assertEqual(self.observers(), 'observer-releases/' + A)

    def test_a_commit_without_a_green_gate_or_off_main_is_refused_before_any_change(self):
        self.green = {B}
        with self.assertRaisesRegex(deploy.DeployError, 'not green'):
            self.deploy(A)
        self.green, self.on_main = {A, B}, {B}
        with self.assertRaisesRegex(deploy.DeployError, 'not on GitHub main'):
            self.deploy(A)
        self.assertFalse(os.path.lexists(self.base / 'observers-current'))
        self.assertFalse((self.base / 'observer-releases').exists())

    def test_an_observer_release_that_changed_on_disk_is_refused(self):
        self.deploy(A)
        (self.base / 'observer-releases' / A / 'watcher/w.mjs').write_text('edited\n')
        with self.assertRaisesRegex(deploy.DeployError, 'differ from commit'):
            self.deploy(A)

    def test_a_rehearsal_base_restarts_nothing(self):
        self.link('goal.service')
        with patch.object(deploy, 'BASE', self.home / 'rehearsal'):
            self.deploy(A)
        self.assertEqual(self.systemctl, [])

    def test_a_commit_that_does_not_run_a_linked_unit_from_observers_current_is_refused(self):
        self.link('goal.service')
        self.deploy(B)
        self.trees[A] = dict(tree('a'), **{'systemd/goal.service': GATE})
        with self.assertRaisesRegex(deploy.DeployError, 'does not run goal.service from observers-current'):
            self.deploy(A)
        old = 'd' * 40
        self.trees[old] = {path: text for path, text in tree('d').items() if path != 'systemd/goal.service'}
        self.green.add(old)
        self.on_main.add(old)
        with self.assertRaisesRegex(deploy.DeployError, 'does not run goal.service'):
            self.deploy(old)
        self.assertEqual(self.observers(), 'observer-releases/' + B)

    def test_a_router_deploy_does_not_wait_for_an_observer_deploy_once_the_pointer_exists(self):
        self.deploy(A)
        with open(self.base / 'observers.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            deploy.seed_observers(B)
        self.assertEqual(self.observers(), 'observer-releases/' + A)

    def test_the_router_deploy_starts_the_pointer_once_and_never_moves_it(self):
        with redirect_stdout(io.StringIO()):
            deploy.seed_observers(A)
            deploy.seed_observers(B)
        self.assertEqual(self.observers(), 'observer-releases/' + A)


class FactoryHealth(unittest.TestCase):
    def test_reads_the_port_that_systemd_reports(self):
        for port in (43002, 3002):
            with self.subTest(port=port), \
                    patch.object(subprocess, 'check_output', return_value=f'OTHER="two words" PORT={port}\n') as show, \
                    patch.object(deploy.urllib.request, 'urlopen') as get:
                get.return_value.__enter__.return_value.read.return_value = b'ok\n'
                deploy.factory_health()
            show.assert_called_once_with(
                ['systemctl', '--user', 'show', '-p', 'Environment', '--value', deploy.DASHBOARD_UNIT],
                text=True, timeout=30)
            get.assert_called_once_with(f'http://127.0.0.1:{port}/healthz', timeout=1)


if __name__ == '__main__':
    unittest.main()
