import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'router'))
import heavy
import ssh_transport as transport


class Transport(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(mock.patch.object(transport, 'ROOT', folder))
        stack.enter_context(mock.patch.dict(transport.HEALTHY_MASTERS, clear=True))
        stack.enter_context(mock.patch.object(transport.time, 'monotonic', lambda: self.now))
        stack.enter_context(mock.patch.object(transport.time, 'time', lambda: self.now))
        stack.enter_context(mock.patch.object(transport.subprocess, 'run', side_effect=self.ssh_control))
        self.now = 100
        self.control, _ = transport.paths('fixture', [], None)
        self.masters = {}
        self.addCleanup(self.stop_all_masters)
        self.master_up(101)
        self.check_s = .01
        self.reachable = True
        self.actions = []
        self.session_rc = 0
        self.session_timeout = False
        self.backend = heavy.SSHBackend('fixture', {}, {})
        self.backend.ssh_options = lambda: []

    def master_up(self, label):
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(self.control)
        listener.listen()
        self.masters[label] = (subprocess.Popen(['sleep', '60']), listener)
        self.pid = label

    def master_down(self, keep_socket=False):
        process, listener = self.masters.pop(self.pid)
        process.kill()
        process.wait()
        listener.close()
        if not keep_socket:
            os.unlink(self.control)
        self.pid = None

    def stop_all_masters(self):
        for process, listener in self.masters.values():
            process.kill()
            process.wait()
            listener.close()

    def ssh_control(self, command, **kwargs):
        if '-O' in command:
            action = command[command.index('-O') + 1]
        else:
            self.assertIn('-M', command)
            action = 'start'
        self.actions.append(action)
        if action == 'check':
            self.now += min(self.check_s, kwargs['timeout'])
            if self.check_s > kwargs['timeout']:
                raise subprocess.TimeoutExpired(command, kwargs['timeout'])
            if self.pid is None or not os.path.lexists(self.control):
                return subprocess.CompletedProcess(command, 255, '', '')
            return subprocess.CompletedProcess(command, 0, '', f'Master running (pid={self.masters[self.pid][0].pid})')
        if action == 'stop':
            self.master_down()
            return subprocess.CompletedProcess(command, 0)
        if self.reachable:
            self.master_up(102)
        self.check_s = .01
        return subprocess.CompletedProcess(command, 0 if self.reachable else 255, b'',
                                           b'' if self.reachable else b'No route to host\n')

    def ssh_session(self, command, **kwargs):
        self.assertEqual(command[0], transport.SSH)
        self.assertEqual(command[-2:], ['fixture', 'fixture-command'])
        self.actions.append(('session', self.pid))
        if self.pid is None or not os.path.lexists(self.control):
            log = command[command.index('-E') + 1]
            Path(log).write_text('Control socket connect(x): No such file or directory\r\n')
            return subprocess.CompletedProcess(command, 255, b'', b'')
        if self.session_timeout:
            raise subprocess.TimeoutExpired(command, kwargs['timeout'], b'partial', b'timeout detail\n')
        return subprocess.CompletedProcess(command, self.session_rc, kwargs['input'] or b'ok', b'')

    def call(self, **kwargs):
        with mock.patch.object(heavy, 'run_capture', side_effect=self.ssh_session):
            return self.backend._ssh('fixture-command', **kwargs)

    def test_slow_master_drains_and_the_command_uses_a_fresh_master(self):
        self.check_s = .51
        self.assertEqual(self.call(input='λ').stdout, 'λ')
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.actions, ['check', 'stop', 'start', 'check', ('session', 102), ('session', 102)])

    def test_prolonged_check_timeout_can_recycle_the_master(self):
        self.check_s = 4
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.actions, ['check', 'stop', 'start', 'check', ('session', 102)])

    def test_nine_operations_use_one_check_and_ttl_expiry_checks_again(self):
        for _ in range(9):
            self.assertEqual(self.call().stdout, 'ok')
        self.assertEqual(self.actions, ['check'] + [('session', 101)] * 9)
        self.now += 21
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.actions[-2:], ['check', ('session', 101)])

    def test_transport_failure_invalidates_cache_but_remote_exit_does_not(self):
        self.assertEqual(self.call().returncode, 0)
        self.session_rc = 1
        self.assertEqual(self.call().returncode, 1)
        self.session_rc = 255
        self.assertEqual(self.call().returncode, 255)
        self.session_rc = 0
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.actions, ['check', ('session', 101), ('session', 101),
                                        ('session', 101), 'check', ('session', 101)])

    def test_timeout_keeps_partial_output_and_invalidates_cache(self):
        self.session_timeout = True
        result = self.call()
        self.assertEqual(result.returncode, 255)
        self.assertEqual(result.stdout, 'partial')
        self.assertIn('timeout detail\nssh connection timed out', result.stderr)
        self.session_timeout = False
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.actions, ['check', ('session', 101), 'check', ('session', 101)])

    def test_slot_wait_fits_inside_the_operation_deadline(self):
        _, prefix = transport.paths('fixture', [], None)
        self.backend.cfg['ssh_transport'] = {'max_sessions': 1}
        with open(prefix + '.session.0', 'a') as occupied:
            fcntl.flock(occupied, fcntl.LOCK_EX)
            with mock.patch.object(transport.time, 'sleep', side_effect=self.advance):
                result = self.call(timeout=1.2)
        self.assertEqual(result.returncode, 255)
        self.assertIn('ssh local_wait timed out', result.stderr)
        self.assertEqual(self.actions, [])
        self.assertAlmostEqual(self.now, 100.2)

    def advance(self, seconds):
        self.now += seconds

    def test_cooldown_blocks_another_recycle_until_it_expires(self):
        self.check_s = .6
        self.assertEqual(self.call().returncode, 0)
        self.now += 21
        self.check_s = .6
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.actions.count('stop'), 1)
        self.now += 10
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.actions.count('stop'), 2)

    def test_unreachable_host_recycles_once_then_circuit_opens(self):
        self.check_s = .6
        self.reachable = False
        for _ in range(6):
            result = self.call()
            self.assertEqual(result.returncode, 255)
            self.assertIn('ssh transport unavailable', result.stderr)
        self.assertEqual(self.actions, ['check', 'stop', 'start', 'check', 'start', 'check', 'start'])

    def test_a_cached_master_that_crashed_is_not_reused(self):
        self.assertEqual(self.call().returncode, 0)
        transport.save_state(self.control + '.reset', {'time': self.now})
        self.master_down(keep_socket=True)
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.actions, ['check', ('session', 101), 'check', 'start', 'check', ('session', 102)])

    def test_a_cached_master_whose_socket_is_gone_is_not_reused(self):
        self.assertEqual(self.call().returncode, 0)
        transport.save_state(self.control + '.reset', {'time': self.now})
        os.unlink(self.control)
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.actions, ['check', ('session', 101), 'check', 'start', 'check', ('session', 102)])

    def test_a_master_started_here_is_cached_with_its_pid(self):
        self.check_s = .6
        self.assertEqual(self.call().returncode, 0)
        transport.save_state(self.control + '.reset', {'time': self.now})
        self.master_down(keep_socket=True)
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.actions, ['check', 'stop', 'start', 'check', ('session', 102),
                                        'check', 'start', 'check', ('session', 102)])

    def test_threshold_can_be_configured(self):
        self.backend.cfg['ssh_transport'] = {'master_slow_check_s': .8}
        self.check_s = .6
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.actions, ['check', ('session', 101)])


class LaneBreaker(unittest.TestCase):
    """main() is the CLI heavy runs for lane="probe"; its timeouts must count on the probe lane only."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        fake = self.fake = Path(folder.name) / 'hanging-ssh'
        fake.write_text('#!/bin/sh\n'
                        'case " $* " in\n'
                        '  *" -O check "*) echo "Master running (pid=4242)" >&2; exit 0;;\n'
                        '  *" -M "*|*" -O "*) exit 0;;\n'
                        'esac\n'
                        'exec sleep 30\n')
        fake.chmod(0o755)
        root = Path(folder.name) / 'state'
        for patcher in (mock.patch.object(transport, 'SSH', str(fake)), mock.patch.object(transport, 'ROOT', str(root)),
                        mock.patch.dict(transport.HEALTHY_MASTERS, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(signal.signal, signal.SIGALRM, signal.getsignal(signal.SIGALRM))

    def test_probe_timeouts_leave_the_default_lane_open(self):
        options = ['-o', 'BatchMode=yes']
        settings = {'lane': 'probe', 'operation_timeout_s': .3, 'failure_limit': 3}
        argv = ['ssh_transport.py', 'fixture', json.dumps(options), json.dumps(settings), '--', 'fixture', 'true']
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual([transport.main(argv) for _ in range(3)], [255, 255, 255])
        _, default = transport.paths('fixture', options, None)
        self.assertEqual(transport.read_state(default), {})
        self.assertFalse(transport.is_open('fixture', options, None))
        self.assertTrue(transport.is_open('fixture', options, 'probe'))

    def test_a_timeout_during_the_new_master_check_ends_the_operation(self):
        self.fake.write_text('#!/bin/sh\n'
                             'case " $* " in\n'
                             '  *" -O check "*) [ -e "$0.up" ] && exec sleep 30; exit 255;;\n'
                             '  *" -M "*) : > "$0.up"; exit 0;;\n'
                             'esac\n'
                             'exec sleep 30\n')
        settings = {'lane': 'probe', 'operation_timeout_s': .3}
        argv = ['ssh_transport.py', 'fixture', '[]', json.dumps(settings), '--', 'fixture', 'true']
        started = time.monotonic()
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(transport.main(argv), 255)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn('timed out', stderr.getvalue())


if __name__ == '__main__':
    unittest.main()
