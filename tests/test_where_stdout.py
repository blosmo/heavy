"""the stdout contract of `heavy where`. Tools read the LAST stdout line as the result
(a land router, a release kit's mini router). Refusal lines printed to stdout after the result line made gates read
"local run refused" as the result. The result line stays last; reasons go to stderr."""
import io
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
import heavy
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


def run(*args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        heavy.where_result(*args, **kwargs)
    return out.getvalue(), err.getvalue()


class WhereStdout(unittest.TestCase):
    def test_routed(self):
        out, err = run(T("{mini3}"), "compute", "medium", 2, "measured capacity 40.0%; free cores 4.0")
        self.assertEqual(out, T("{mini3} (compute class, medium kind, 2 cpus: measured capacity 40.0%; free cores 4.0)\n"))
        self.assertEqual(err, "")

    def test_queued_reasons_on_stderr_and_result_last_on_stdout(self):
        out, err = run(None, "compute", "medium", 0, "would queue: no eligible measured host",
                       {T("{linux1}"): "no real CPU idle", T("{mini3}"): "peak model: idle 2% (0.2 cores) below need 1.0"})
        self.assertEqual(out.splitlines(), ["queued (compute class, medium kind, 0 cpus: would queue: no eligible measured host)"])
        self.assertTrue(out.endswith(")\n"))
        self.assertNotIn("refused host=", out)
        self.assertEqual([l.split()[1] for l in err.splitlines()], [T("host={linux1}"), T("host={mini3}")])

    def test_strict_pin(self):
        out, err = run(None, "compute", "medium", 0, "would queue: no eligible measured host", {}, T("{linux1}"))
        self.assertEqual(len(out.splitlines()), 1)
        self.assertTrue(out.startswith("queued ("))
        self.assertIn(T("refused host={linux1} rule="), err)
        out, err = run(None, "compute", "medium", 0, "would queue: no eligible measured host",
                       {T("{linux1}"): T("{linux1}: gate lane of example__{agents-dev} not offered")}, T("{linux1}"))
        self.assertEqual(out.splitlines()[-1][:8], "queued (")
        self.assertEqual(err.count(T("refused host={linux1}")), 1)


if __name__ == "__main__":
    unittest.main()
