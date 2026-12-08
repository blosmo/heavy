import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
import heavy
from remote import cr_remote


class CapabilityCacheIsolation(unittest.TestCase):
    def test_only_the_current_release_publishes_capabilities_to_the_sampler(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            shared = root / "caps"
            installed = root / "installed"
            installed.mkdir()
            live = root / "releases/current/router/heavy.py"
            (installed / "heavy.py").symlink_to(live)
            checkout = root / "checkout/router/heavy.py"
            other_checkout = root / "other-checkout/router/heavy.py"

            def local_probe(command, **kwargs):
                env = dict(word.split("=", 1) for word in shlex.split(command) if word.startswith("CR_CAP_PROBES="))
                with patch.dict(os.environ, env), patch.object(cr_remote.subprocess, "Popen") as spawn:
                    caps = cr_remote.probe_capabilities()
                if spawn.called:
                    with patch.dict(os.environ, spawn.call_args.kwargs["env"], clear=True):
                        cr_remote.cmd_cap_refresh()
                payload = {"capabilities": caps, "runner": "fixture", "copy_hygiene_policy": None}
                return subprocess.CompletedProcess([], 0, json.dumps(payload), "")

            def read(source, command):
                with patch.object(heavy, "HEAVY_SOURCE", str(source)):
                    cfg = {"capability_probes": {"tool": {"cmd": command}}}
                    backend = heavy.SSHBackend("fixture", {}, cfg)
                    with patch.object(backend, "_ssh", side_effect=local_probe), \
                         patch.object(backend, "remote_command", return_value="probe"), \
                         patch.object(heavy, "copy_policy_supported", return_value=False):
                        return backend.probe()["capabilities"]

            with patch.object(heavy, "DATA", str(installed)), \
                 patch.object(heavy, "runner_version", return_value="fixture"), \
                 patch.object(heavy.ssh_transport, "is_open", return_value=False), \
                 patch.object(cr_remote, "CAP_CACHE", str(shared)):
                self.assertEqual(read(live, "exit 0"), {})
                self.assertTrue(read(live, "exit 0")["tool"]["ok"])
                before = shared.read_bytes()
                self.assertTrue(read(checkout, "exit 0")["tool"]["ok"])
                self.assertEqual(read(checkout, "exit 1"), {})
                self.assertFalse(read(checkout, "exit 1")["tool"]["ok"])
                self.assertEqual(read(other_checkout, "exit 1"), {})
                self.assertEqual(shared.read_bytes(), before)
                self.assertTrue(cr_remote.sample_caps(docker_cache=str(root / "no-docker"))["tool"]["ok"])

    def test_a_node_job_refreshes_even_when_the_generic_host_sample_is_fresh(self):
        cfg = {"machines": {"box": {"ssh_host": "box"}}}
        pin = "26.13.1"
        name = "node@" + pin
        plain = {"node_versions": [pin]}
        pinned = dict(plain, capabilities={name: {"ok": True, "age_s": 0}})
        with tempfile.TemporaryDirectory() as cache, patch.object(heavy, "CACHE", cache), \
                patch.object(heavy, "capability_cache_scope", return_value="live"), \
                patch.object(heavy, "host_excluded", return_value=False), \
                patch.object(heavy, "gate_backend") as backend, patch.dict(heavy._GATE_JOB, {}, clear=True):
            backend.return_value.probe.side_effect = [plain, pinned]
            self.assertNotIn("capabilities", heavy.cached_probe("box", cfg))
            heavy._GATE_JOB["node_pin"] = pin
            self.assertEqual(heavy.cached_probe("box", cfg).get("capabilities"), pinned["capabilities"])
            self.assertEqual(heavy.cached_probe("box", cfg).get("capabilities"), pinned["capabilities"])
            heavy._GATE_JOB.clear()
            self.assertNotIn("capabilities", heavy.cached_probe("box", cfg))
            self.assertEqual(backend.return_value.probe.call_count, 2)

    def test_a_timed_out_node_refresh_publishes_a_fresh_named_failure(self):
        name, command = "node@26.13.1", "test " + "x" * 200
        request = json.dumps({"scope": "live", "probes": {name: command}})

        def time_out(args, *, timeout, **kwargs):
            self.assertEqual(timeout, 120)
            raise subprocess.TimeoutExpired(args, timeout)

        with tempfile.TemporaryDirectory() as folder, \
                patch.object(cr_remote, "CAP_CACHE", str(Path(folder) / "caps")), \
                patch.dict(os.environ, {"CR_CAP_PROBES": request}), \
                patch.object(cr_remote.subprocess, "run", side_effect=time_out):
            cr_remote.cmd_cap_refresh()
            verdict = cr_remote.probe_capabilities()[name]
        self.assertIs(verdict["ok"], False)
        self.assertLess(verdict["age_s"], cr_remote.capability_ttl(name))
        self.assertEqual(verdict["error"], "probe timed out after 120s")

    def test_refresh_without_caller_identity_leaves_shared_cache_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            shared = Path(folder) / "caps"
            with patch.object(cr_remote, "CAP_CACHE", str(shared)), \
                 patch.dict(os.environ, {"CR_CAP_PROBES": '{"probes":{"tool":"exit 0"}}'}, clear=True):
                cr_remote.cmd_cap_refresh()
            self.assertFalse(shared.exists())
