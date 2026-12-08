"""a Linux job host (linux1). The runner reads /proc; heavy routes only the jobs
that the host's rule allows, and machines.<x>.enabled false turns the host off.

This file is in tests/ and not in router/: deploy.py refuses a new file in a managed section after enrollment.
"""
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
sys.path.insert(0, os.path.join(ROOT, "router", "remote"))
import heavy
import cr_remote
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)

def fake_files(files):
    return lambda path: files.get(path)


class HostRule(unittest.TestCase):
    def cfg(self, **machine):
        rule = {"repos": [T("example__{app}")], "requirements_ok": ["browser"], "deny_any": [r"/opt/homebrew", r"\bdocker\b"]}
        return {"machines": {"box": dict({"enabled": True, "jobs": rule}, **machine), "mini": {}}}

    def job(self, **extra):
        return dict({"cmd": "npx vitest run --shard=1/4", "root": "/r", "repo_key": T("example__{app}"),
                     "job_class": "compute", "requirements": [], "env_keys": []}, **extra)

    def test_a_job_that_matches_the_rule_may_go(self):
        self.assertIsNone(heavy.host_job_refusal("box", self.cfg(), self.job()))
        self.assertIsNone(heavy.host_job_refusal("box", self.cfg(), self.job(requirements=["browser"], job_class="browser")))

    def test_each_line_of_the_rule_refuses(self):
        f = lambda **k: heavy.host_job_refusal("box", self.cfg(), self.job(**k))
        self.assertIn("repo", f(repo_key="contoso__workshop"))
        self.assertIn("deny", f(cmd="/opt/homebrew/opt/node@22/bin/node x.mjs"))
        self.assertIn("deny", f(cmd="docker compose up"))
        self.assertIn("docker", f(needs_docker=True))
        self.assertIn("docker", f(shared_services=True))
        self.assertIn("docker", f(services=True))          # browser services: the per-job relay calls back to a Mac
        self.assertIn("requirement", f(requirements=["node22-path"]))
        self.assertIn("secret", f(env_keys=["GITHUB_TOKEN"]))
        self.assertIsNone(f(env_keys=["HEAVY_SET_OUT", "COMPUTE_LANE"]))

    def test_the_local_agents_runner_job_may_go_only_where_the_rule_says_so(self):
        job = self.job(local_agent_ci=True, needs_docker=True, repo_key=None, cmd=T("./runner.sh generic {app} 64 heavy x {linux1}"))
        self.assertIn("docker", heavy.host_job_refusal("box", self.cfg(), job))
        cfg = self.cfg()
        cfg["machines"]["box"]["jobs"]["local_agent"] = True
        self.assertIsNone(heavy.host_job_refusal("box", cfg, job))
        cfg["machines"]["box"]["enabled"] = False
        self.assertIn("off", heavy.host_job_refusal("box", cfg, job))

    def test_enabled_false_is_the_off_switch_even_without_a_job(self):
        cfg = self.cfg(enabled=False)
        self.assertIn("off", heavy.host_job_refusal("box", cfg, {}))
        with mock.patch.dict(heavy._GATE_JOB, {}, clear=True):
            self.assertTrue(heavy.host_excluded("box", cfg))
            self.assertFalse(heavy.host_excluded("box", self.cfg()))      # status: no job, the host is listed

    def test_a_host_with_no_rule_is_unchanged(self):
        cfg = self.cfg()
        with mock.patch.dict(heavy._GATE_JOB, self.job(repo_key="other", cmd="docker run x"), clear=True):
            self.assertFalse(heavy.host_excluded("mini", cfg))
            self.assertTrue(heavy.host_excluded("box", cfg))

    def test_linux_host_uses_the_configured_tool_exceptions(self):
        cfg = {"machines": {T("{linux1}"): {"platform": "linux", "jobs": {
            "requirements_ok": ["browser", "docker", "node22-path"],
            "deny_any": [r"/opt/homebrew(?!/opt/node@22/bin/(?:node|npm|npx)\b)"],
        }}}}
        ok = self.job(repo_key=T("example__{web}"), cmd="sh -c 'node scripts/check-generated.mjs'")
        self.assertIsNone(heavy.host_job_refusal(T("{linux1}"), cfg, ok))
        web = {"repo_key": T("example__{web}")}
        # node22-path is offered and only the node@22 keg's node, npm and npx pass the Homebrew deny
        self.assertIsNone(heavy.host_job_refusal(T("{linux1}"), cfg, self.job(cmd="/opt/homebrew/opt/node@22/bin/node t.mjs", requirements=["node22-path"], **web)))
        self.assertIsNone(heavy.host_job_refusal(T("{linux1}"), cfg, self.job(cmd="/opt/homebrew/opt/node@22/bin/npm test", **web)))
        self.assertIsNotNone(heavy.host_job_refusal(T("{linux1}"), cfg, self.job(cmd="/opt/homebrew/bin/node t.mjs", **web)))
        self.assertIsNotNone(heavy.host_job_refusal(T("{linux1}"), cfg, self.job(cmd="/opt/homebrew/opt/node@22/bin/node t.mjs; /opt/homebrew/bin/jq .", **web)))
        self.assertIsNotNone(heavy.host_job_refusal(T("{linux1}"), cfg, self.job(requirements=["java"], **web)))




class DiskProbeLines(unittest.TestCase):
    def test_a_linux_host_sends_proc_readers_and_a_mini_keeps_sysctl(self):
        self.assertIn("/proc/vmstat", heavy.LINUX_MEMORY_LINES)
        self.assertNotIn("sysctl", heavy.LINUX_MEMORY_LINES)
        self.assertNotIn("vm_stat", heavy.LINUX_MEMORY_LINES)


class LinuxRunner(unittest.TestCase):
    FILES = {
        "/proc/meminfo": "MemTotal:       61875000 kB\nMemFree: 1000 kB\nMemAvailable:   50000000 kB\nSwapTotal: 1048576 kB\nSwapFree: 524288 kB\n",
        "/proc/stat": "cpu  100 5 50 800 20 3 2 0 0 0\ncpu0 1 1 1 1 1 1 1 0 0 0\n",
        "/proc/vmstat": "pswpin 7\npswpout 9\n",
    }

    def setUp(self):
        patches = [mock.patch.object(cr_remote, "LINUX", True), mock.patch.object(cr_remote, "read_text", fake_files(self.FILES))]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_counters_have_the_macos_shape(self):
        counters = cr_remote.LinuxCounters()
        self.assertEqual(counters.cpu_ticks(), [100, 55, 820, 5])
        self.assertEqual(counters.swapouts(), 9)
        self.assertEqual(counters.sysctl("hw.memsize"), 61875000 * 1024)
        self.assertEqual(counters.sysctl("kern.memorystatus_level"), 80)
        self.assertEqual(counters.sysctl("kern.memorystatus_vm_pressure_level"), 1)
        self.assertIsNone(counters.sysctl("kern.other"))
        swap = cr_remote.warning_swap_sample()
        self.assertEqual((swap["in"], swap["out"], swap["used"], swap["free"]), (7, 9, 0.5, 0.5))

    def test_tree_copies_and_caches_follow_the_platform(self):
        with mock.patch.object(cr_remote.sys, "platform", "linux"):
            self.assertEqual(cr_remote.clone_tree_cmd(), ["/bin/cp", "-a", "--reflink=auto"])
            self.assertEqual(cr_remote.playwright_cache(), os.path.join(cr_remote.BASE, "ms-playwright"))
        with mock.patch.object(cr_remote.sys, "platform", "darwin"):
            self.assertEqual(cr_remote.clone_tree_cmd(), ["/bin/cp", "-cR"])
            self.assertEqual(cr_remote.clone_tree_cmd(preserve=True), ["/bin/cp", "-cRp"])

    def test_a_linux_job_gets_the_real_tmp_folder(self):
        storage = {"short_tmp": {"path": "/tmp/cr-1234abcd", "target": "/tmp/compute-router-job-20000101000000-0003/tmp"}}
        self.assertEqual(cr_remote.job_tmpdir(storage), "/tmp/compute-router-job-20000101000000-0003/tmp")
        with mock.patch.object(cr_remote, "LINUX", False):
            self.assertEqual(cr_remote.job_tmpdir(storage), "/tmp/cr-1234abcd")

class OsFilter(unittest.TestCase):
    """heavy --os darwin|linux (COMPUTE_OS) limits a job to hosts of that platform."""
    CFG = {"machines": {"mac": {}, "box": {"platform": "linux", "enabled": True}, "mac2": {"platform": "darwin"}}}

    def job(self, **extra):
        return dict({"cmd": "python3 -m unittest", "root": "/r", "job_class": "compute", "requirements": [], "env_keys": []}, **extra)

    def test_no_filter_means_every_host(self):
        for name in ("mac", "box", "mac2"):
            self.assertIsNone(heavy.host_job_refusal(name, self.CFG, self.job()))

    def test_darwin_keeps_a_job_off_linux(self):
        self.assertEqual(heavy.host_platform("mac", self.CFG), "darwin")
        self.assertIn("--os darwin", heavy.host_job_refusal("box", self.CFG, self.job(os="darwin")))
        self.assertIsNone(heavy.host_job_refusal("mac", self.CFG, self.job(os="darwin")))
        self.assertIsNone(heavy.host_job_refusal("mac2", self.CFG, self.job(os="darwin")))

    def test_linux_keeps_a_job_off_the_macs(self):
        self.assertIn("--os linux", heavy.host_job_refusal("mac", self.CFG, self.job(os="linux")))
        self.assertIsNone(heavy.host_job_refusal("box", self.CFG, self.job(os="linux")))

    def test_the_filter_also_excludes_the_host(self):
        with mock.patch.dict(heavy._GATE_JOB, {"os": "darwin", "cmd": "x", "root": "/r"}, clear=False):
            self.assertTrue(heavy.host_excluded("box", self.CFG))
            self.assertFalse(heavy.host_excluded("mac", self.CFG))
        self.assertFalse(heavy.host_excluded("box", self.CFG))


if __name__ == "__main__":
    unittest.main()
