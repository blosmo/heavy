"""Gate planning cannot grant resources or bypass normal admission guards."""
import copy
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'router'))
import gate_capacity
import heavy
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


class GateCapacityTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(machines={T('{mini1}'): dict(cores=10)})
        self.probe = dict(ncpu=10, cpu_busy=3.9, load=[10, 8, 7], mem_free_pct=70,
                          tools=['python3', 'node@22'], jobs_writable=True, capabilities={})
        self.router = Mock()
        self.router._GATE_JOB = {}
        self.router.host_excluded.return_value = False
        self.router.probe_health_reason.side_effect = heavy.probe_health_reason
        self.router.admission_probe.return_value = self.probe
        self.router.host_headroom.return_value = 0
        self.router.capability_block.return_value = None
        self.router.measured_mini.return_value = .61
        self.router.admission_jobs.return_value = []
        self.router.mini_start_slot_block.return_value = None
        self.router.suite_gate.return_value = (True, '')

    def sample(self):
        return gate_capacity.host_capacity(self.router, self.cfg, T('{mini1}'), 1.5, ())

    def test_gate_capacity_reuses_the_router_fit_and_reports_idle_cpu(self):
        row = self.sample()
        self.assertTrue(row['eligible'])
        self.assertEqual(row['max_workers'], 8)
        self.assertEqual(row['idle_cores'], 6.1)
        self.router.probe_health_reason.assert_called_once_with(self.probe)
        self.router.infra_health.assert_not_called()
        self.router.measured_mini.assert_called_once()
        self.assertNotIn('need', self.router.measured_mini.call_args.kwargs)

    def test_policy_probe_capability_and_tool_fail_closed(self):
        self.router.host_excluded.return_value = True
        self.assertFalse(self.sample()['eligible'])
        self.router.host_excluded.return_value = False
        for change in (dict(jobs_writable=False), dict(disk_slow={'internal': 'timed out'}), dict(tools=['python3'])):
            before = copy.deepcopy(self.probe)
            self.probe.update(change)
            self.assertFalse(self.sample()['eligible'])
            self.probe.clear()
            self.probe.update(before)
        self.assertFalse(gate_capacity.host_capacity(self.router, self.cfg, T('{mini1}'), 1.5, (T('gate_{web}'),))['eligible'])

    def test_normal_memory_disk_cpu_guards_and_suite_cap_are_never_waived(self):
        self.router.measured_mini.return_value = None
        self.assertFalse(self.sample()['eligible'])
        self.router.measured_mini.return_value = .5
        self.router.mini_start_slot_block.return_value = 'standing suite requirement'
        self.assertFalse(self.sample()['eligible'])



    def test_context_restores_existing_job_and_lane_even_on_error(self):
        self.router._GATE_JOB.update(existing='value')
        with patch.dict(gate_capacity.os.environ, {'COMPUTE_LANE': 'work'}):
            with self.assertRaises(ValueError):
                with gate_capacity.gate_context(self.router, T('{web}'), 'gate'):
                    self.assertTrue(self.router._GATE_JOB['dry'])
                    self.assertTrue(self.router._GATE_JOB['admission_advisory'])
                    self.assertEqual(gate_capacity.os.environ['COMPUTE_LANE'], 'gate')
                    raise ValueError('stop')
            self.assertEqual(gate_capacity.os.environ['COMPUTE_LANE'], 'work')
        self.assertEqual(self.router._GATE_JOB, dict(existing='value'))

    def test_only_eligible_macs_are_ordered_by_idle_cpu(self):
        cfg = dict(machines={h:{} for h in (T('{mini3}'),T('{mini1}'),T('{laptop}'),heavy.LOCAL_HOST,T('{linux1}'),'linux')})
        self.router.host_platform.side_effect = lambda h, c: 'linux' if h == 'linux' else 'darwin'
        with patch.object(gate_capacity, 'host_capacity', side_effect=lambda r,c,h,*a: dict(eligible=h!=T('{mini1}'), idle_cores=9 if h==T('{mini3}') else 5, running=0)):
            result = gate_capacity.snapshot(self.router, cfg, T('{web}'))
        self.assertEqual(result['order'], [T('{mini3}'),T('{laptop}')])
        self.assertEqual(set(result['hosts']), {T('{mini3}'),T('{mini1}'),T('{laptop}')})
        self.assertTrue(result['advisory'])


    def test_new_cli_is_opt_in_and_starts_no_job(self):
        with patch.object(heavy, 'load_cfg', return_value=self.cfg), patch.object(heavy, 'refresh_copy_hygiene'), patch.object(gate_capacity, 'main', return_value=0) as query, patch.object(heavy.sys, 'argv', ['heavy','gate-capacity','--repo',T('{web}')]):
            self.assertEqual(heavy._main(), 0)
        query.assert_called_once_with(heavy, self.cfg, ['--repo',T('{web}')])
