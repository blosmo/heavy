"""docker and --services jobs on a Linux host (linux1, Docker CE).

The runner labels what a job creates (docker shim), removes it by label when the job ends, starts --services as
per-job containers with a password made for the job, and heavy lets the host take such jobs when its rule offers
"docker". This file is in tests/ and not in router/: deploy.py refuses a new file in a managed section after enrollment.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
sys.path.insert(0, os.path.join(ROOT, "router", "remote"))
import heavy
import cr_remote
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)


class Shim(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="docker-shim-test-")
        self.shim = os.path.join(self.tmp, "docker")
        with open(self.shim, "w") as stream:
            stream.write(cr_remote.DOCKER_SHIM)
        os.chmod(self.shim, 0o700)
        self.fake = os.path.join(self.tmp, "real-docker")
        with open(self.fake, "w") as stream:
            stream.write("#!/bin/sh\nfor a in \"$@\"; do printf '%s\\n' \"$a\"; done\n")
        os.chmod(self.fake, 0o700)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def argv(self, *args, job="20260112-ab12"):
        env = dict(os.environ, HEAVY_REAL_DOCKER=self.fake, HEAVY_DOCKER_JOB=job)
        return subprocess.run([sys.executable, self.shim] + list(args), env=env, capture_output=True, text=True,
                              check=True).stdout.splitlines()

    def test_created_things_get_the_job_label(self):
        self.assertEqual(self.argv("run", "--rm", "alpine", "true"),
                         ["run", "--label", "heavy.job=20260112-ab12", "--rm", "alpine", "true"])
        self.assertEqual(self.argv("--context", "default", "network", "create", "n1"),
                         ["--context", "default", "network", "create", "--label", "heavy.job=20260112-ab12", "n1"])
        self.assertEqual(self.argv("volume", "create", "v")[:4], ["volume", "create", "--label", "heavy.job=20260112-ab12"])
        self.assertEqual(self.argv("build", "-t", "x", ".")[:3], ["build", "--label", "heavy.job=20260112-ab12"])

    def test_other_commands_pass_unchanged(self):
        for args in (["ps", "-a"], ["image", "inspect", "x"], ["rm", "-f", "c"], ["exec", "c", "run"], ["compose", "up", "-d"]):
            self.assertEqual(self.argv(*args), args)
        self.assertEqual(self.argv("run", "x", job=""), ["run", "x"])


class Cleanup(unittest.TestCase):
    def test_removes_containers_networks_volumes_by_label_never_images(self):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            listing = {"ps": "c1\nc2\n", "network": "n1\n", "volume": "v1\n"}
            out = listing.get(argv[1], "") if "--filter" in argv and "label=heavy.job=J1" in argv else ""
            return subprocess.CompletedProcess(argv, 0, out, "")
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        with mock.patch.object(cr_remote.subprocess, "run", run), mock.patch.object(cr_remote, "BASE", base):
            got = cr_remote.docker_job_cleanup("J1")
        self.assertEqual((got["containers"], got["networks"], got["volumes"], got["errors"]), (2, 1, 1, []))
        removes = [c for c in calls if "--filter" not in c]
        self.assertIn([cr_remote.REAL_DOCKER, "rm", "-f", "-v", "c1", "c2"], removes)
        self.assertIn([cr_remote.REAL_DOCKER, "network", "rm", "n1"], removes)
        self.assertIn([cr_remote.REAL_DOCKER, "volume", "rm", "-f", "v1"], removes)
        self.assertFalse(any("rmi" in c or "prune" in c or ("image" in c and "rm" in c) for c in calls))
        filters = [c[c.index("--filter") + 1] for c in calls if "--filter" in c]
        self.assertIn("label=com.docker.compose.project=heavy-j1", filters)

    def test_setup_puts_the_shim_first(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        env = {"PATH": "/usr/bin:/bin"}
        with mock.patch.object(cr_remote, "BASE", base):
            shim_dir = cr_remote.docker_job_setup("20260112-AB", env)
        self.assertTrue(env["PATH"].startswith(shim_dir + os.pathsep))
        self.assertEqual((env["HEAVY_DOCKER_JOB"], env["COMPOSE_PROJECT_NAME"]), ("20260112-AB", "heavy-20260112-ab"))
        self.assertTrue(os.access(os.path.join(shim_dir, "docker"), os.X_OK))


SVC = {"postgres": {"image": "postgres:16-alpine", "ports": ["127.0.0.1:55432:5432"],
                    "env_run": {"POSTGRES_USER": "postgres", "POSTGRES_PASSWORD": "postgres", "POSTGRES_DB": "t"},
                    "export": {"DATABASE_URL": "postgresql://postgres:postgres@127.0.0.1:55432/t"}},
       "redis": {"image": "redis:7-alpine", "ports": ["127.0.0.1:56379:6379"], "env_run": {},
                 "export": {"REDIS_URL": "redis://127.0.0.1:56379"}}}


class JobServices(unittest.TestCase):
    def test_per_job_containers_with_a_job_password_and_free_ports(self):
        calls, envs, confs = [], [], []

        def run(argv, **kw):
            calls.append(argv)
            envs.append(kw.get("env") or {})
            if "-v" in argv:
                source = argv[argv.index("-v") + 1].split(":")[0]
                folder = os.path.dirname(source)
                confs.append((open(source).read(), os.stat(folder).st_mode & 0o777, folder))
            if argv[1] == "port":
                return subprocess.CompletedProcess(argv, 0, "127.0.0.1:%s\n" % ("40001" if "postgres" in argv[2] else "40002"), "")
            return subprocess.CompletedProcess(argv, 0, "29.9\n", "")
        env = {"PATH": "/usr/bin"}
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        with mock.patch.object(cr_remote.subprocess, "run", run), mock.patch.object(cr_remote.time, "sleep", lambda s: None), \
                mock.patch.object(cr_remote, "log", lambda *a: None), mock.patch.object(cr_remote, "BASE", base):
            started = cr_remote.linux_job_services(["postgres", "redis"], SVC, "J7", env)
        self.assertEqual(started, ["postgres", "redis"])
        runs = [c for c in calls if c[1] == "run"]
        self.assertEqual([c[c.index("--name") + 1] for c in runs], ["cr-j7-postgres", "cr-j7-redis"])
        for c in runs:
            self.assertIn("heavy.job=J7", c)
            self.assertIn("127.0.0.1::%s" % ("5432" if "postgres" in " ".join(c) else "6379"), c)
            self.assertNotIn("--restart", c)
        # the passwords never appear in an argv: `-e NAME` takes the value from the docker client's environment,
        # redis-server reads a config file from a private folder that is gone after the start
        self.assertIn("POSTGRES_PASSWORD", runs[0])
        pg_password = envs[calls.index(runs[0])]["POSTGRES_PASSWORD"]
        self.assertNotEqual(pg_password, "postgres")
        self.assertEqual(env["DATABASE_URL"], "postgresql://postgres:%s@127.0.0.1:40001/t" % pg_password)
        self.assertNotIn("--requirepass", runs[1])
        self.assertEqual(runs[1][runs[1].index("redis:7-alpine") + 1:runs[1].index("redis:7-alpine") + 3],
                         ["redis-server", "/run/cr-redis.conf"])
        text, mode, folder = confs[0]
        self.assertEqual(mode, 0o700)
        self.assertFalse(os.path.exists(folder))
        redis_password = text.split()[1]
        self.assertEqual(text, "requirepass %s\n" % redis_password)
        self.assertEqual(env["REDIS_URL"], "redis://default:%s@127.0.0.1:40002" % redis_password)
        self.assertNotEqual(pg_password, redis_password)
        for argv in calls:
            self.assertFalse(any(pg_password in a or redis_password in a for a in argv), argv)


class HostRule(unittest.TestCase):
    def cfg(self, *ok):
        return {"machines": {T("{linux1}"): {"platform": "linux", "jobs": {"repos": [T("example__{app}")], "requirements_ok": list(ok)}},
                             T("{mini2}"): {}}}

    def job(self, **extra):
        return dict({"cmd": "node test/fixtures/ssh-setup/linux-e2e.mjs", "repo_key": T("example__{app}"), "job_class": "compute",
                     "requirements": [], "env_keys": []}, **extra)

    def test_docker_and_shared_services_need_docker_in_the_rule(self):
        self.assertIn("no docker", heavy.host_job_refusal(T("{linux1}"), self.cfg("browser"), self.job(needs_docker=True)))
        self.assertIsNone(heavy.host_job_refusal(T("{linux1}"), self.cfg("docker"), self.job(needs_docker=True)))
        self.assertIsNone(heavy.host_job_refusal(T("{linux1}"), self.cfg("docker"), self.job(needs_docker=True, services=True,
                                                                                      shared_services=True)))

    def test_browser_services_go_through_the_callers_forward(self):
        job = self.job(services=True, shared_services=False, needs_docker=False, job_class="browser", requirements=["browser"])
        self.assertIsNone(heavy.host_job_refusal(T("{linux1}"), self.cfg("docker", "browser"), dict(job, services_host=T("{mini2}"))))
        self.assertIn("no docker", heavy.host_job_refusal(T("{linux1}"), self.cfg("browser"), dict(job, services_host=T("{mini2}"))))


class ServicesDisk(unittest.TestCase):
    def test_a_linux_host_reads_its_own_docker_root(self):
        seen = []

        class Backend(object):
            def _ssh(self, command, timeout=None):
                seen.append(command)
                return subprocess.CompletedProcess(command, 0, "Filesystem 1024-blocks Used Available Capacity Mounted\n/dev/x 1 1 805010616 12% /\n", "")
        cfg = {"machines": {T("{linux1}"): {"platform": "linux"}, T("{mini1}"): {}}}
        with mock.patch.object(heavy, "backend_for", lambda name, c: Backend()):
            self.assertEqual(heavy.services_disk_preflight(T("{linux1}"), cfg), (True, None))
            heavy.services_disk_preflight(T("{mini1}"), cfg)
        self.assertNotIn("colima", seen[0])
        self.assertIn("/var/lib/docker", seen[0])
        self.assertIn("colima ssh", seen[1])


if __name__ == "__main__":
    unittest.main()
