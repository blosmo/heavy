import os
import unittest
from unittest.mock import patch
import heavy

class ProGateTests(unittest.TestCase):
    def test_explicit_opt_in_and_switch(self):
        cfg = {'local_lane': {'require_opt_in': True}}
        with patch.dict(os.environ, {}, clear=True):
            for value in (None, '', '0', 'true', ' 1 '):
                env = {} if value is None else {'COMPUTE_PRO_OK': value}
                self.assertTrue(heavy.pro_refused(cfg, env), value)
            self.assertFalse(heavy.pro_refused(cfg, {'COMPUTE_PRO_OK': '1'}))
            self.assertFalse(heavy.pro_refused({'local_lane': {'require_opt_in': False}}, {}))
        with patch.dict(os.environ, {'COMPUTE_PRO_OK': '1'}):
            self.assertFalse(heavy.pro_refused(cfg, {}))
            self.assertTrue(heavy.pro_refused(cfg, {'COMPUTE_PRO_OK': '0'}))

    def test_temporary_pro_is_not_a_mini(self):
        cfg = {'machines': {heavy.LOCAL_HOST: {'ssh_host': heavy.LOCAL_HOST}, 'mini': {}, 'alias': {'ssh_host': heavy.LOCAL_HOST}}}
        self.assertTrue(heavy.host_excluded(heavy.LOCAL_HOST, cfg))
        self.assertTrue(heavy.host_excluded('alias', cfg))
        self.assertFalse(heavy.host_excluded('mini', cfg))

    def test_busy_minis_queue_instead_of_pro(self):
        cfg = {'machines': {heavy.LOCAL_HOST: {}, 'mini': {}}, 'queue_timeout_s': 900}
        with patch.object(heavy, 'class_prefer', return_value=[heavy.LOCAL_HOST, 'mini']), \
             patch.object(heavy, 'admission_probe', return_value={'tools': []}), \
             patch.object(heavy, 'measured_mini', return_value=None), \
             patch.object(heavy, 'measured_pro', side_effect=AssertionError('pro considered')), \
             patch.object(heavy, 'mini_start_slot_block', return_value=None):
            host, why, _ = heavy.pick_measured('compute', cfg, None, (2, 1), (), None, 'quick', None)
        self.assertIsNone(host)
        self.assertIn('would queue', why)

if __name__ == '__main__':
    unittest.main()
