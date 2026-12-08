"""Cross-host environment isolation and missing caller-path verdicts."""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'router'))
sys.path.insert(0, os.path.join(ROOT, 'router', 'remote'))
import heavy
import cr_remote


class RemoteEnvironment(unittest.TestCase):
    def test_temp_and_host_identity_never_leave_caller_even_with_explicit_env(self):
        values = dict(TMPDIR='/run/user/1001/job', TMP='/linux/tmp', TEMP='/linux/temp',
                      HOME='/caller', PATH='/caller/bin', PWD='/caller/repo', OLDPWD='/old', TZ='Europe/Lisbon')
        with mock.patch.dict(os.environ, values, clear=True):
            self.assertEqual(heavy.passthrough_env({'env_passthrough': ['*']}, values), {'TZ': 'Europe/Lisbon'})

    def test_paths_are_relocated_and_urls_and_non_paths_survive(self):
        env = dict(TMPDIR='/run/job', TMP='/tmp/a', TEMP='/tmp/b',
                   OUTPUT='/mnt/linux-only/output', INPUT='/repo/fixture.json',
                   ESCAPE='/repo/../caller', PYTHONPATH='/caller/lib:/opt/custom',
                   URL='https://example.com/data', FLAG='1', PLAYWRIGHT_BROWSERS_PATH='/caller/browsers')
        with mock.patch.dict(os.environ, {'HEAVY_OUTPUT_DIR': '/nowhere-out'}), mock.patch.dict(heavy._REF_JOB, orig_cwd='/nowhere'):
            os.environ.pop('TMPDIR', None)
            specs, pulls = heavy.translate_env_paths(env, '/repo', 'job', {})
        self.assertEqual(env, {'URL': 'https://example.com/data', 'FLAG': '1'})
        self.assertEqual(specs['INPUT'], {'type': 'wt', 'rel': 'fixture.json'})
        self.assertEqual(specs['OUTPUT']['type'], 'scratch')
        self.assertEqual(specs['ESCAPE']['type'], 'scratch')
        self.assertEqual(specs['PLAYWRIGHT_BROWSERS_PATH']['type'], 'pwcache')
        self.assertNotIn('TMPDIR', specs)
        self.assertEqual(pulls, [])     # outside the work tree and the heavy output folder: never copied back

    def pulled(self, env, root='/repo', cfg=None, cwd='/nowhere-cwd', tmpdir=None, out='/nowhere-out'):
        environ = {'HEAVY_OUTPUT_DIR': out}
        if tmpdir:
            environ['TMPDIR'] = tmpdir
        with mock.patch.dict(os.environ, environ, clear=True), mock.patch.dict(heavy._REF_JOB, orig_cwd=cwd):
            specs, pulls = heavy.translate_env_paths(dict(env), root, 'job', cfg or {}, note=False)
        return specs, [row[1] for row in pulls]

    def test_env_paths_are_copied_back_only_below_the_heavy_output_folder(self):
        with tempfile.TemporaryDirectory() as out:
            inside = os.path.join(out, 'run1', 'report')
            env = dict(E2E_REPORT=inside, PW_OUTPUT='/home/ci/.ssh', E2E_ESCAPE=out + '/../elsewhere')
            specs, pulls = self.pulled(env, out=out)
            self.assertEqual(pulls, [inside])
            self.assertEqual(specs['PW_OUTPUT']['type'], 'scratch')

    def test_a_private_tmpdir_the_caller_folder_and_configured_roots_are_accepted(self):
        with tempfile.TemporaryDirectory() as base:
            tmp = os.path.join(base, 'agent-tmp-w1')
            os.mkdir(tmp, 0o700)
            proof = os.path.join(tmp, 'browser-proof')
            cwd = os.path.join(base, 'project')
            extra = os.path.join(base, 'extra')
            env = dict(E2E_PROOF_DIR=proof, E2E_CWD_OUT=os.path.join(cwd, 'out'), E2E_EXTRA=os.path.join(extra, 'x'),
                       E2E_OTHER=os.path.join(base, 'other'))
            _, pulls = self.pulled(env, cwd=cwd, tmpdir=tmp, cfg={'sync': {'env_output_roots': [extra, 'relative']}})
            self.assertEqual(sorted(pulls), sorted([proof, os.path.join(cwd, 'out'), os.path.join(extra, 'x')]))
            _, pulls = self.pulled(env, cwd=cwd, tmpdir=tmp)            # no configured root: extra is refused
            self.assertNotIn(os.path.join(extra, 'x'), pulls)
            os.chmod(tmp, 0o777)                                        # a TMPDIR others can write is not trusted
            _, pulls = self.pulled(dict(E2E_PROOF_DIR=proof), tmpdir=tmp)
            self.assertEqual(pulls, [])
            os.chmod(tmp, 0o700)
            link = os.path.join(base, 'tmp-link')
            os.symlink(tmp, link)                                       # nor a TMPDIR that is a link
            _, pulls = self.pulled(dict(E2E_PROOF_DIR=os.path.join(link, 'browser-proof')), tmpdir=link)
            self.assertEqual(pulls, [])

    def test_work_tree_paths_stay_work_tree_files(self):
        specs, pulls = self.pulled(dict(E2E_RESULTS='/repo/test-results/run'))
        self.assertEqual(specs['E2E_RESULTS'], {'type': 'wt', 'rel': 'test-results/run'})
        self.assertEqual(pulls, [])

    def test_linux_executable_paths_are_never_rewritten_as_scratch_or_foreign_cache(self):
        chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        env = dict(CHROME_PATH=chrome, PUPPETEER_EXECUTABLE_PATH="/opt/google/chrome/chrome",
                   CHROMIUM_PATH="/repo/bin/chromium",
                   PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH="/Library/cache/chromium-1248/chrome-mac/Chromium",
                   PLAYWRIGHT_BROWSERS_PATH="/Library/cache")
        specs, pulls = heavy.translate_env_paths(env, "/repo", "job", {}, note=False, linux_host=True)
        self.assertEqual(specs, {"CHROMIUM_PATH": {"type": "wt", "rel": "bin/chromium"},
                                 "PLAYWRIGHT_BROWSERS_PATH": {"type": "pwcache", "suffix": ""}})
        self.assertEqual(pulls, [])
        self.assertEqual(env["CHROME_PATH"], chrome)
        mac_specs, _ = heavy.translate_env_paths(dict(CHROME_PATH=chrome), "/repo", "job", {}, note=False)
        self.assertEqual(mac_specs["CHROME_PATH"]["type"], "scratch")

    def test_linux_uses_the_requested_playwright_revision_and_keeps_host_executables(self):
        with tempfile.TemporaryDirectory() as cache, mock.patch.object(cr_remote, "playwright_cache", return_value=cache):
            def browser(relative):
                file = os.path.join(cache, relative)
                os.makedirs(os.path.dirname(file), exist_ok=True)
                with open(file, "w"):
                    pass
                os.chmod(file, 0o700)
                return file

            pinned = browser("chromium-999/chrome-linux64/chrome")
            newer = browser("chromium-1000/chrome-linux64/chrome")
            mac = browser("Google Chrome.app/Contents/MacOS/Google Chrome")
            mac_alias = os.path.join(cache, "chrome")
            os.symlink(mac, mac_alias)
            env = dict(CHROME_PATH=mac, PUPPETEER_EXECUTABLE_PATH=mac_alias, CHROMIUM_PATH=newer)
            cr_remote.linux_browser_env(env, pinned)
            self.assertEqual(env, dict(CHROME_PATH=pinned, PUPPETEER_EXECUTABLE_PATH=pinned,
                                       CHROMIUM_PATH=newer, PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=pinned))
            env = {}
            cr_remote.linux_browser_env(env)
            self.assertEqual(set(env.values()), {newer})

    def test_linux_uses_system_chrome_when_the_cache_has_no_browser(self):
        env = dict(CHROME_PATH="/missing")
        system = "/usr/bin/google-chrome-stable"
        with mock.patch.object(cr_remote, "playwright_cache", return_value="/missing-cache"), \
                mock.patch.object(cr_remote, "linux_browser_path", side_effect=lambda path: path == system):
            cr_remote.linux_browser_env(env)
        self.assertEqual(set(env.values()), {system})

    def test_linux_unsets_stale_paths_when_no_browser_exists(self):
        env = dict(CHROME_PATH="/missing", E2E_BROWSER="webkit")
        with mock.patch.object(cr_remote, "playwright_cache", return_value="/missing-cache"), \
                mock.patch.object(cr_remote, "linux_browser_path", return_value=False):
            cr_remote.linux_browser_env(env)
        self.assertEqual(env, {"E2E_BROWSER": "webkit"})

    def test_both_platforms_use_owned_temp_and_override_legacy_caller_values(self):
        with tempfile.TemporaryDirectory() as temp:
            for linux in (True, False):
                with mock.patch.object(cr_remote, 'LINUX', linux):
                    env = dict(TMPDIR='/caller-only', TMP='/caller-only', TEMP='/caller-only')
                    temporary = mock.Mock()
                    temporary.name = temp
                    cr_remote.set_job_temp(env, None, temporary)
                    self.assertEqual(set(env.values()), {temp})
                    storage = {'short_tmp': {'path': '/tmp/cr-12345678', 'target': '/host/job/tmp'}}
                    cr_remote.set_job_temp(env, storage)
                    self.assertEqual(set(env.values()), {'/host/job/tmp' if linux else '/tmp/cr-12345678'})

    def test_missing_caller_path_is_infrastructure_but_project_failures_are_not(self):
        values = ['/run/user/1001/worker', '/repo/fixture', 'https://example.com', '/opt/lib:/mnt/lib']
        for message in (
            "FileNotFoundError: [Errno 2] No such file or directory: '/run/user/1001/worker/tmp'",
            "ENOENT: open '/mnt/lib/input'",
            '/opt/lib does not exist',
        ):
            self.assertTrue(heavy.caller_path_failure(1, message, values, '/repo'))
            self.assertFalse(heavy.caller_path_failure(0, message, values, '/repo'))
        for message in (
            "ENOENT: open '/repo/fixture'", "ENOENT: open '/project/missing'",
            "ENOENT: open '/run/user/1001/worker-other'",
            "ENOENT: open '/other/run/user/1001/worker'",
            '/run/user/1001/worker exists\nNo such file or directory: /unrelated',
            'test failed: /run/user/1001/worker',
        ):
            self.assertFalse(heavy.caller_path_failure(1, message, values, '/repo'))


if __name__ == '__main__':
    unittest.main()
