"""Host-side pressure starts before the admission floor and uses copy guards."""
import contextlib
import io
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), 'router'))
import heavy
from remote import cr_remote as remote
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


class Pressure(unittest.TestCase):
    def policy(self, **extra):
        return dict(enabled=True, floor_gb=20, copy_gb=5, default_need_gb=5,
                    min_idle_s=1800, prerequisites={}, **extra)

    def test_trigger_before_floor_includes_live_job_reservation(self):
        jobs = [{'wt_name': 'active', 'disk_need_gb': 7}]
        p = self.policy()
        self.assertIsNone(remote.pressure_request(p, jobs, 33))
        req = remote.pressure_request(p, jobs, 32)
        self.assertAlmostEqual(req['min_free_gb'], 30 + 7 * 1073741824 / 1e9)
        self.assertEqual(req['busy'], ['active'])
        for flag in ('reap_e2e', 'reap_orphans', 'reap_job_roots', 'reap_docker_stale',
                     'reap_nmcache', 'purge_trash'):
            self.assertFalse(req[flag])
        for field in ('results_max_h', 'incoming_max_h', 'docker_prune_h'):
            self.assertNotIn(field, req)
        self.assertEqual(req['wt_min_idle_s'], 1800)
        self.assertIsNone(remote.pressure_request({}, jobs, 0))

    def test_mini2_defers_release_and_unknown_lane(self):
        p = self.policy(defer_release=True)
        for job in ({}, {'queue_lane': 'release'}):
            self.assertIsNone(remote.pressure_request(p, [job], 1))
        self.assertIsNotNone(remote.pressure_request(p, [{'queue_lane': 'gate'}], 1))

    def test_sampler_starts_detached_child_without_waiting_and_rate_limits(self):
        state = {'disk': 24}
        with mock.patch.object(remote, 'STORAGE_PRESSURE_POLICY', self.policy()), \
             mock.patch.object(remote.subprocess, 'Popen') as start:
            remote.maybe_storage_pressure(state, [])
            self.assertEqual(start.call_args.args[0][-1], 'pressure-cleanup')
            self.assertTrue(start.call_args.kwargs['start_new_session'])
            start.return_value.wait.assert_not_called()
            remote.maybe_storage_pressure(state, [])
            self.assertEqual(start.call_count, 1)

    def test_only_activated_bundle_can_start_pressure_cleanup(self):
        with mock.patch.object(remote, 'BUNDLED', True), \
             mock.patch.object(remote, 'STORAGE_PRESSURE_POLICY', self.policy()), \
             mock.patch.object(remote, 'pressure_watch_target', return_value='/other/runner') as target, \
             mock.patch.object(remote.subprocess, 'Popen') as start:
            remote.maybe_storage_pressure({'disk': 24}, [])
            start.assert_not_called()
            target.return_value = remote.RUNNER_DIR
            remote.maybe_storage_pressure({'disk': 24}, [])
            start.assert_called_once()

    def test_legacy_watch_identity_accepts_macos_framework_python(self):
        with tempfile.TemporaryDirectory() as base:
            os.mkdir(os.path.join(base, 'tmp'))
            with open(os.path.join(base, 'tmp', 'pressure-watch.json'), 'w') as output:
                json.dump({'pid': 1234, 'at': time.time()}, output)
            runner_dir = os.path.join(base, 'runners', 'fixture')
            interpreter = '/Xcode/Python3.framework/Versions/3.9/Resources/Python.app/Contents/MacOS/Python'
            script = os.path.join(base, 'bin', 'cr_remote.py')
            command = f'{os.getuid()} {interpreter} -B {script} pressure-watch'
            with mock.patch.multiple(remote, BASE=base, RUNNER_DIR=runner_dir, LINUX=False), \
                 mock.patch.object(remote.subprocess, 'check_output', return_value=command), \
                 mock.patch.object(remote.os, 'kill') as terminate:
                remote.retire_legacy_pressure_watch()
            terminate.assert_called_once_with(1234, signal.SIGTERM)

    def test_pressure_uses_serialized_final_guard_and_local_cooldown(self):
        with tempfile.TemporaryDirectory() as base:
            os.mkdir(os.path.join(base, 'tmp'))
            def cleanup():
                req = json.load(sys.stdin)
                self.assertGreater(req['min_free_gb'], 20)
                print(json.dumps({'deleted': [], 'kept_busy': ['live-copy']}))
            with mock.patch.object(remote, 'BASE', base), \
                 mock.patch.object(remote, 'STORAGE_PRESSURE_POLICY', self.policy()), \
                 mock.patch.object(remote, 'ensure_dirs'), \
                 mock.patch.object(remote, 'running_jobs', return_value=[]), \
                 mock.patch.object(remote, 'free_gb', return_value=24), \
                 mock.patch.object(remote, 'cmd_cleanup_serialized', side_effect=cleanup) as run:
                remote.cmd_pressure_cleanup()
                remote.cmd_pressure_cleanup()
                self.assertEqual(run.call_count, 1)
            with open(os.path.join(base, 'tmp', 'pressure-last.json')) as f:
                result = json.load(f)
            self.assertEqual(result['kept_busy'], ['live-copy'])

    def test_resident_budget_holds_the_same_reading_for_five_minutes(self):
        policy = self.policy(storage_budget={"warm_gib": 20})
        now = time.time()
        reading = {"at": now - 299, "used_bytes": 24*2**30, "cap_bytes": 20*2**30, "complete": True}
        with mock.patch.object(remote, "mac_storage_reading", return_value=reading):
            self.assertFalse(remote.mac_storage_budget_due(policy))
            reading["at"] = now - 301
            self.assertTrue(remote.mac_storage_budget_due(policy))

    def test_budget_change_requires_current_measurement(self):
        reading = {"at": time.time(), "cap_bytes": 28 * 2**30, "used_bytes": 26 * 2**30,
                   "complete": True}
        with mock.patch.object(remote, "mac_storage_reading", return_value=reading):
            self.assertFalse(remote.mac_storage_budget_due({"storage_budget": {"warm_gib": 28}}))
            self.assertTrue(remote.mac_storage_budget_due({"storage_budget": {"warm_gib": 48}}))

    def test_resident_pass_does_not_need_queue_samples_or_a_caller_timer(self):
        with tempfile.TemporaryDirectory() as base:
            os.mkdir(os.path.join(base, 'tmp'))
            disk = mock.Mock(f_bavail=24_000_000, f_frsize=1000)
            with mock.patch.object(remote, 'BASE', base), \
                 mock.patch.object(remote, 'STORAGE_PRESSURE_POLICY', self.policy()), \
                 mock.patch.object(remote, 'ensure_dirs'), \
                 mock.patch.object(remote, 'bounded', return_value=(disk, None)), \
                 mock.patch.object(remote, 'running_jobs', return_value=[]), \
                 mock.patch.object(remote, 'maybe_storage_pressure') as trigger, \
                 mock.patch.object(sys, 'argv', ['remote', 'pressure-watch', '--count', '1']):
                remote.cmd_pressure_watch()
                trigger.assert_called_once()
                self.assertEqual(trigger.call_args.args[0]['disk'], 24)
                self.assertFalse(remote.pressure_watch_active())  # lease was released
            with open(os.path.join(base, 'tmp', 'pressure-watch.json')) as f:
                self.assertEqual(json.load(f)['free_gb'], 24)

    def test_old_runner_push_keeps_persisted_host_policy(self):
        with tempfile.TemporaryDirectory() as base:
            os.mkdir(os.path.join(base, 'tmp'))
            path = os.path.join(base, 'tmp', 'pressure-policy.json')
            with open(path, 'w') as f:
                json.dump(self.policy(), f)
            self.assertEqual(remote.read_pressure_policy(base), self.policy())
            os.unlink(path)
            # A linked policy must never authorize reads outside the router root.
            os.symlink('/nonexistent-private-target', path)
            self.assertEqual(remote.read_pressure_policy(base), {})

    def test_disabled_resident_does_not_create_host_state(self):
        with mock.patch.object(remote, 'STORAGE_PRESSURE_POLICY', {}), \
             mock.patch.object(remote, 'ensure_dirs') as ensure:
            remote.cmd_pressure_watch()
            ensure.assert_not_called()

    def test_fixed_admission_floor_converts_gib_to_host_decimal_gb(self):
        cfg = {'cleanup': {'host_pressure_enabled': True},
               'disk_gate': {'remote_internal_floor_gb': 20}, 'machines': {T('{mini1}'): {}}}
        p = heavy.storage_pressure_policy(T('{mini1}'), cfg)
        self.assertAlmostEqual(p['floor_gb'], 20 * 1073741824 / 1e9)
        # A running 5 GiB job plus a measured 6 GB copy triggers before this free value.
        req = remote.pressure_request(p, [{'disk_need_gb': 5}], 32.8)
        self.assertIsNotNone(req)
        self.assertGreater(req['min_free_gb'], 38)

    def test_mini1_pressure_and_admission_use_the_same_floor(self):
        cfg = {'cleanup': {'host_pressure_enabled': True},
               'disk_gate': {'remote_internal_floor_gb': 20},
               'machines': {T('{mini1}'): {'disk_floor_gb': 12,
                                     'overlay_copies': {'enabled': True, 'trees_cap_gb': 5}}}}
        policy = heavy.storage_pressure_policy(T('{mini1}'), cfg)
        self.assertEqual(heavy.internal_disk_floor(T('{mini1}'), cfg), 12)
        self.assertAlmostEqual(policy['floor_gb'], 12 * 2**30 / 1e9)
        request = remote.pressure_request(policy, [], 5)
        self.assertEqual(remote.overlay_rule(request)['trees_cap_gb'], 5)

    def test_embedded_policy_tracks_host_floor_and_no_private_probes(self):
        cfg = {'cleanup': {'host_pressure_enabled': True},
               'machines': {T('{mini3}'): {'disk_floor_gb': 30,
                                     'cleanup_copy_prerequisites': {'u7': T('~/{web}-private/saved-snapshot')}}}}
        p = heavy.storage_pressure_policy(T('{mini3}'), cfg)
        self.assertAlmostEqual(p['floor_gb'], 30 * 1073741824 / 1e9)
        self.assertEqual(p['copy_gb'], 6)
        self.assertEqual(p['prerequisites']['u7'], T('~/{web}-private/saved-snapshot'))
        self.assertNotIn('capability_probes', p)
        self.assertFalse(heavy.storage_pressure_policy(T('{mini3}'), {'machines': {}}))


if __name__ == '__main__':
    unittest.main()
