from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
import heavy
import peak_admission


class GateArchivePeaks(unittest.TestCase):
    def test_cpu_and_memory_history_follow_the_gate_task_across_commands(self):
        tasks = {"cr-pr-gate-tests": 1.0, "cr-pr-gate-router": 2.0}
        history = []
        for task, peak in tasks.items():
            for index in range(5):
                command = f"/bin/sh tests/file-{index}.sh"
                history.append({"host": "fixture-host", "class": "compute", "task": task, "cmd": command,
                                "signature_family": peak_admission.family_of(command),
                                "resources": {"cpu_peak": peak, "memory_peak_gb": peak}})

        cpu = peak_admission.PeakHistory(history)
        for task, peak in tasks.items():
            with self.subTest(task=task):
                signature = peak_admission.signature(None, "compute", "python3 -m unittest test_future", task)
                self.assertEqual(cpu.lookup(signature), ([peak] * 5, "coarse"))
                self.assertEqual(heavy.memory_ask(history, signature, "compute"), (peak, "coarse", 5))
