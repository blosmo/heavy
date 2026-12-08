import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
import heavy


class ProbeTransportGuard(unittest.TestCase):
    def test_real_ssh_probe_raises_before_launch(self):
        backend = heavy.SSHBackend("unit-test.invalid", {}, {})
        with self.assertRaisesRegex(AssertionError, "test suite blocked SSH transport"):
            backend.probe()

    def test_direct_ssh_raises_before_launch(self):
        with self.assertRaisesRegex(AssertionError, "test suite blocked SSH transport"):
            subprocess.run(["/usr/bin/ssh", "-V"], check=True)
