"""count rules that do not protect anything named go.

1. The start-up charge never exceeds the measured history: a command with some runs (fewer than min_samples) is
   charged at most its highest measured peak + margin, not the class default of 3.5-4.5 CPUs.
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
import peak_admission
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


class HistoryCap(unittest.TestCase):
    def settings(self, **extra):
        return dict(peak_admission.SETTINGS, **extra)

    def history(self, peaks, repo="other__repo"):
        rows = [{"ts": "2026-01-13T10:%02d:00+00:00" % i, "cmd": "python3 -m unittest test_a", "class": "compute",
                 "host": T("{mini3}"), "repo": repo, "signature_family": "v2:[\"python\", \"-m\", \"unittest\"]",
                 "resources": {"cpu_peak": p}} for i, p in enumerate(peaks)]
        return peak_admission.PeakHistory(rows, self.settings())

    def sig(self):
        return {"repo": "new__repo", "class": "compute", "family": "v2:[\"python\", \"-m\", \"unittest\"]", "task_shape": None}

    def test_a_command_with_few_runs_elsewhere_is_charged_by_them(self):
        cpus, source, n = peak_admission.reserve(self.history([0.7, 0.9]), self.sig(), "compute", "python3 -m unittest test_a",
                                                 self.settings())
        self.assertAlmostEqual(cpus, 0.9 + 0.25)
        self.assertEqual(source, "class-default+history-cap")
        self.assertEqual(n, 2)

    def test_no_runs_keeps_the_class_default(self):
        default = peak_admission.class_default("compute", self.settings())
        cpus, source, _ = peak_admission.reserve(self.history([]), self.sig(), "compute", "x", self.settings())
        self.assertEqual((cpus, source), (default, "class-default"))

    def test_a_declared_ask_still_wins_and_a_heavy_past_run_is_not_lowered(self):
        cpus, _, _ = peak_admission.reserve(self.history([0.7]), self.sig(), "compute", "x", self.settings(), declared=2.0)
        self.assertEqual(cpus, 2.0)
        cpus, source, _ = peak_admission.reserve(self.history([9.0]), self.sig(), "compute", "x", self.settings())
        self.assertEqual(source, "class-default")          # the measured peak is above the default: no cap


if __name__ == "__main__":
    unittest.main()
