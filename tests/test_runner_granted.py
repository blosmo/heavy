"""a held large runner counts at its admitted size for its whole life.

The local agent launches `./runner.sh browser web <nonce>` with HEAVY_RESERVE_CPUS=8 (peak 8): admission
checked granted + 8 <= cap, but the running record counted 2 (its `cpus`) because the large label is not in
the command. `heavy status` shows the granted total on stderr."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
sys.path.insert(0, os.path.join(ROOT, "router", "remote"))
import cr_remote
import heavy
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


class RunnerGranted(unittest.TestCase):
    def test_a_held_runner_counts_its_peak_for_its_whole_life(self):
        job = {"cmd": T("./runner.sh browser {web} 2e54e33599de4a93"), "cpus": 2, "peak_reservation_cpus": 8.0}
        self.assertEqual(cr_remote.granted_cpus(job), 8)
        self.assertEqual(cr_remote.granted_cpus(dict(job, peak_reservation_cpus=None)), 2)
        # other jobs keep their granted cpus
        self.assertEqual(cr_remote.granted_cpus({"cmd": "npm test", "cpus": 2, "peak_reservation_cpus": 6.0}), 2)

    def test_the_host_records_the_peak(self):
        source = open(os.path.join(ROOT, "router", "remote", "cr_remote.py")).read()
        self.assertIn('"peak_reservation_cpus": header.get("peak_reservation_cpus")', source)


if __name__ == "__main__":
    unittest.main()
