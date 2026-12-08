"""Gate copies use the internal root without changing host accounting or other lanes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'router'))
import gate_paths
import heavy
import system_config
from remote import cr_remote as remote
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)

NORMAL = '/Volumes/CIVOL/router'
INTERNAL = T('/Users/{mini3}/compute-router.noindex')
MACHINE = dict(base_dir=NORMAL, gate_storage=dict(base_dir=INTERNAL, min_free_gb=30))


class GatePaths(unittest.TestCase):
    def test_mini3_gate_routes_to_internal_disk_before_probing(self):
        cfg = dict(machines={T('{mini3}'): MACHINE})
        with patch.dict(os.environ, dict(COMPUTE_LANE='work')):
            work_cache = heavy.probe_cache_file(T('{mini3}'), cfg)
            self.assertEqual(heavy.gate_backend(T('{mini3}'), cfg).base, NORMAL)
        with patch.dict(os.environ, dict(COMPUTE_LANE='gate')):
            self.assertNotEqual(heavy.probe_cache_file(T('{mini3}'), cfg), work_cache)
            self.assertEqual(heavy.gate_backend(T('{mini3}'), cfg).base, INTERNAL)
            self.assertEqual(heavy.backend_for(T('{mini3}'), cfg).base, NORMAL)
        with patch.dict(os.environ, dict(COMPUTE_LANE='')), \
                patch.dict(heavy._GATE_JOB, {'preland': True}, clear=True):
            self.assertEqual(heavy.gate_backend(T('{mini3}'), cfg).base, INTERNAL)
        with patch.dict(os.environ, dict(COMPUTE_LANE='')), \
                patch.dict(heavy._GATE_JOB, {'lane': True, 'release': True}, clear=True):
            self.assertEqual(heavy.gate_backend(T('{mini3}'), cfg).base, NORMAL)
        for lane in ('batch', 'release', 'hotfix', ''):
            with patch.dict(os.environ, dict(COMPUTE_LANE=lane)):
                self.assertEqual(heavy.gate_backend(T('{mini3}'), cfg).base, NORMAL)


    def test_home_disk_probe_uses_the_local_read_only_path(self):
        host = T("{linux1}")
        with tempfile.TemporaryDirectory() as folder:
            cfg = {"machines": {host: {"platform": "linux", "local_disk_probe_path": folder}},
                   "callers": {"hosts": {host: {"hostnames": ["controller-fixture"]}}}}
            result = subprocess.CompletedProcess([], 0, "/dev/root 200000000 80000000 104857600 41% /\n", "")
            with patch.object(heavy, "AGENT_HOME_HOST", host), patch.object(heavy, "CACHE", folder), \
                    patch.object(heavy.sys, "platform", "linux"), \
                    patch.object(heavy.socket, "gethostname", return_value="controller-fixture"), \
                    patch.dict(os.environ, {"COMPUTE_CALLER": host}), \
                    patch.object(heavy, "run_capture", return_value=result) as run, \
                    patch.object(heavy, "backend_for") as backend:
                state = heavy.mini_disk_state(host, cfg, fresh=True)
            self.assertTrue(state["ok"])
            self.assertEqual(state["home_free_gb"], 100)
            self.assertEqual(run.call_args.args[0][-1], folder)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 5)
            backend.assert_not_called()

    def test_home_ssh_disk_fallback_respects_physical_host_and_cache_age(self):
        host = T("{linux1}")
        good = subprocess.CompletedProcess([], 0, "/dev/root 200000000 80000000 104857600 41% /\n", "")
        transient = subprocess.CompletedProcess([], 255, "", "Connection reset by peer")
        backend = Mock()
        backend._ssh.side_effect = [good, transient, transient]
        with tempfile.TemporaryDirectory() as folder, patch.object(heavy, "AGENT_HOME_HOST", host), \
                patch.object(heavy, "CACHE", folder), patch.object(heavy, "backend_for", return_value=backend), \
                patch.object(heavy, "queue_note"), patch.object(heavy, "run_capture") as local, \
                patch.object(heavy.socket, "gethostname", return_value="somewhere-else"), \
                patch.dict(os.environ, {"COMPUTE_CALLER": host}), patch.object(heavy.time, "time", return_value=1000) as clock:
            cfg = {"machines": {host: {"platform": "linux", "local_disk_probe_path": folder}},
                   "callers": {"hosts": {host: {"hostnames": ["controller-fixture"]}}}}
            self.assertTrue(heavy.mini_disk_state(host, cfg, fresh=True)["ok"])
            clock.return_value = 1059
            reuse = heavy.mini_disk_state(host, cfg, fresh=True)
            self.assertTrue(reuse["reused"])
            self.assertEqual(reuse["measured_at"], 1000)
            clock.return_value = 1060
            self.assertFalse(heavy.mini_disk_state(host, cfg, fresh=True)["ok"])
        local.assert_not_called()
        self.assertEqual(backend._ssh.call_args.kwargs, {"timeout": 30, "lane": "probe"})

    def test_ack_root_must_be_configured(self):
        for base in (NORMAL, INTERNAL):
            self.assertTrue(gate_paths.allowed(MACHINE, base))
        for base in ('/some/other/root', None):
            self.assertFalse(gate_paths.allowed(MACHINE, base))

    def test_invalid_path_or_floor_is_rejected(self):
        for change in (dict(base_dir='/etc'), dict(min_free_gb=29), dict(min_free_gb=True), dict(min_free_gb=float('nan'))):
            machine = dict(MACHINE, gate_storage=dict(MACHINE["gate_storage"]))
            machine['gate_storage'].update(change)
            with self.assertRaises(ValueError):
                gate_paths.rule(machine, 'gate')

    def test_backend_recreation_keeps_reserved_root(self):
        cfg = dict(machines={T('{mini3}'): dict(MACHINE, backend='ssh')})
        with patch.dict(heavy._GATE_JOB, dict(storage_base_dirs={T('{mini3}'): INTERNAL}), clear=True):
            backend = heavy.backend_for(T('{mini3}'), cfg)
            self.assertEqual(backend.base, INTERNAL)
            self.assertEqual(cfg['machines'][T('{mini3}')]['base_dir'], NORMAL)

    def test_sample_accounts_for_other_root_process_paths(self):
        paths = remote.job_paths(dict(job='one', wt_name='ovl-one', storage_base_dir=INTERNAL), NORMAL)
        self.assertIn(INTERNAL + '/wt/ovl-one', paths)
        self.assertIn(NORMAL + '/wt/ovl-one', paths)

    def test_reservation_refuses_new_internal_copy_after_floor_crossing(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(remote, 'BASE', directory):
            remote.ensure_dirs()
            request = dict(job='one', wt_name='copy', worktree='fixture', gate_min_free_gb=35)
            stat = Mock(f_bavail=34, f_frsize=10**9)
            with patch.object(remote.os, 'statvfs', return_value=stat):
                with self.assertRaisesRegex(RuntimeError, 'HEAVY_GATE_STORAGE_FLOOR'):
                    remote.reserve_copy_storage(request)
            self.assertFalse(Path(remote.storage_path('one')).exists())

    def test_floor_crossing_never_retries_on_usb(self):
        cfg = dict(machines={T('{mini3}'): MACHINE})
        response = subprocess.CompletedProcess([], 1, '', 'HEAVY_GATE_STORAGE_FLOOR')
        with patch.dict(heavy._GATE_JOB, dict(kind='medium', need_gb=5), clear=True), \
                patch.dict(os.environ, dict(COMPUTE_LANE='gate')), patch.object(heavy, 'queue_note'):
            backend = heavy.gate_backend(T('{mini3}'), cfg)
            with patch.object(backend, '_ssh', return_value=response) as call:
                with self.assertRaisesRegex(RuntimeError, 'HEAVY_GATE_STORAGE_FLOOR'):
                    backend.storage('one', action='reserve', wt_name='copy')
                call.assert_called_once()
                self.assertIn('CR_REMOTE_BASE=' + INTERNAL, call.call_args.args[0])
                self.assertEqual(json.loads(call.call_args.kwargs['input'])['gate_min_free_gib'], 35)
                self.assertEqual(heavy._GATE_JOB['storage_base_dirs'][T('{mini3}')], INTERNAL)

    def test_remote_applies_gib_floor_under_the_reservation_lock(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {'HOME': home}):
            directory = os.path.join(home, 'compute-router.noindex')
            with patch.object(remote, 'BASE', directory):
                remote.ensure_dirs()
                req = dict(job='one', wt_name='copy', worktree='fixture', gate_min_free_gib=35)
                with patch.object(remote.os, 'statvfs', return_value=Mock(f_bavail=34, f_frsize=1024**3)):
                    with self.assertRaisesRegex(RuntimeError, 'HEAVY_GATE_STORAGE_FLOOR'):
                        remote.reserve_copy_storage(req)
                self.assertFalse(Path(remote.storage_path('one')).exists())




if __name__ == '__main__':
    unittest.main()
