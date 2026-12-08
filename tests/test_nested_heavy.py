import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
from remote import nested_heavy as nested
import site_config

ALIASES = site_config.get("remote.wrapper_aliases")    # the agent wrapper names of this site
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


class NestedHeavy(unittest.TestCase):
    def test_selects_work_and_refuses_caller_control_options(self):
        head = "a" * 40
        options, inputs, command = nested.nested_plan([
            "--class", "generic", "-e", "COMPUTE_PRO_OK=0",
            "-e", "COMPUTE_OVERFLOW_OK=0", "-e", "COMPUTE_LEASE1_OK=0", "--remote-ref", head,
            "--input", "/job/tmp/proof=.proof/input", "--", "sh", "-c", "cat .proof/input",
        ])
        self.assertEqual(options, ["--lane", "work", "--class", "generic", "--remote-ref", head])
        self.assertEqual(inputs, [("/job/tmp/proof", ".proof/input")])
        self.assertEqual(command, ["sh", "-c", "cat .proof/input"])
        self.assertEqual(nested.nested_plan(["--", "true"], head)[0],
                         ["--lane", "work", "--remote-ref", head])
        for option in (["--local"], ["--host", "pro"], ["--provider", "lease1"], ["--lease1-only"],
                       ["-e", "COMPUTE_OVERFLOW_OK=1"], ["-e", "COMPUTE_PROVIDER=lease1"],
                       ["--lane", "release"], ["-e", "CIQ_REQUIRED=0"],
                       ["--pull", "path"], ["--kind", "gate"]):
            with self.subTest(option=option), self.assertRaises(ValueError):
                nested.nested_plan(option + ["--", "true"])

    def test_shims_relay_inputs_outputs_and_exit_under_the_caller(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child_cwd = root / "subdir"
            child_cwd.mkdir()
            source = root / "proof"
            source.write_text("staged data")
            caller = root / "fake-heavy.py"
            caller.write_text(
                "import json, os, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "spec = args[args.index('--input') + 1]\n"
                "path, dest = spec.split('=', 1)\n"
                "print(json.dumps(dict(input=pathlib.Path(path).read_text(), dest=dest, cwd=os.getcwd(), "
                "lane=args[1], required=os.environ.get('CIQ_REQUIRED'), parent=os.environ.get('HEAVY_NESTED_PARENT'), "
                "pro=os.environ.get('COMPUTE_PRO_OK'), overflow=os.environ.get('COMPUTE_OVERFLOW_OK'), "
                "history_fork=os.environ.get('HEAVY_HISTORY_FORK'))), flush=True)\n"
                "print('child stderr', file=sys.stderr, flush=True)\n"
                "sys.exit(23)\n"
            )
            runner = Path(nested.__file__).with_name("cr_remote.py")
            env = dict(os.environ, TMPDIR=directory)
            nested.nested_install(root, directory, env, True, str(runner), aliases=ALIASES)

            def exchange(message):
                return nested.nested_remote(root, message)

            header = dict(job_id="parent-fixture", worktree=directory, rel_cwd=".", nested_commit="a" * 40)
            broker = nested.NestedCalls(header, exchange, str(caller))
            try:
                with subprocess.Popen([ALIASES[0], "--", "heavy", "--input", str(source) + "=.proof/input",
                                       "--", "false"], cwd=child_cwd, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) as shim:
                    deadline = time.monotonic() + 8
                    while shim.poll() is None and time.monotonic() < deadline:
                        broker.dispatch(nested.nested_active(root))
                        time.sleep(0.05)
                    if shim.poll() is None:
                        shim.kill()
                    out, error = shim.communicate(timeout=2)
                self.assertEqual(shim.returncode, 23, error)
                self.assertEqual(json.loads(out), {
                    "input": "staged data", "dest": ".proof/input", "cwd": str(child_cwd.resolve()),
                    "lane": "work", "required": "1", "parent": "parent-fixture", "pro": "0", "overflow": "0",
                    "history_fork": "0",
                })
                self.assertEqual(error.strip(), "child stderr")
                self.assertIsNone(nested.nested_active(root))
            finally:
                broker.close()

            nested.nested_install(root, directory, env, False, str(runner), aliases=ALIASES)
            for argv in (["heavy", "--", "true"], [ALIASES[0], "--", "heavy", "true"]):
                result = subprocess.run(argv, env=env, text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 75)
                self.assertIn("only one level", result.stderr)
