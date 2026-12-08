"""With disk_gate.reservations false the disk gate reads the real free space."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))


class DiskReal(unittest.TestCase):
    def test_reservations_false_reads_real_free_space(self):
        import heavy
        from unittest import mock
        cfg = {"machines": {"m": {"disk_floor_gb": 20}}, "disk_gate": {"enabled": True}}
        state = {"ok": True, "home_free_gb": 32.0}
        with mock.patch.object(heavy, "mini_disk_state", lambda name, cfg: state), \
                mock.patch.object(heavy, "gate_reserved_gb", lambda name, p, cfg: (12.0, 3)):
            ok, note = heavy.disk_gate("m", cfg, {}, kind="medium", need=0.5)
            self.assertFalse(ok, note)                       # 32 - 12 - 0.5 < 20 (the mini1 refusal)
            cfg["disk_gate"]["reservations"] = False
            ok, note = heavy.disk_gate("m", cfg, {}, kind="medium", need=0.5)
            self.assertTrue(ok, note)


if __name__ == "__main__":
    unittest.main()
