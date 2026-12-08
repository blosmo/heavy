"""What a side's checks give Heavy and the status: the operating system need and the dashboard's Linux-only skips."""
import unittest

import test_pr_gate as base

pr_gate = base.pr_gate


class SideSuiteTest(unittest.TestCase):
    setUp = base.PrGateTest.setUp
    new_gate = base.PrGateTest.new_gate

    def recording_gate(self):
        self.heavy_calls = []

        def runner(argv, **kwargs):
            if argv[0] == pr_gate.HEAVY:
                self.heavy_calls.append(argv)
            return self.fx.runner(argv, **kwargs)
        return self.new_gate(runner=runner)

    def test_dashboard_status_counts_only_skipped_linux_chromium_tests(self):
        checks = [dict(check, run=[base.sys.executable, '-m', 'unittest', 'discover', '-s', 'dashboard', '-v'])
                  if check['id'] == 'dashboard' else check for check in base.MAIN_CHECKS]
        self.fx.commit_tree(base.MAIN, self.fx.head(base.MAIN), {base.PROJECT_FILE: base.project_file(base.MAIN, checks)})
        for number, mac in ((40, True), (41, False)):
            with self.subTest(mac=mac):
                tests = (
                    "import unittest\n"
                    "class BrowserDiscovery(unittest.TestCase):\n"
                    "    @unittest.skip('another reason')\n"
                    "    def test_other(self): pass\n"
                    f"    @unittest.skipIf({mac}, 'Linux Chromium paths')\n"
                    "    def test_installed(self): pass\n"
                    f"    @unittest.skipIf({mac}, 'Linux Chromium paths')\n"
                    "    def test_on_path(self): pass\n"
                )
                head = self.fx.open_pr(number, base.MAIN, {'dashboard/test_fixture.py': tests})
                self.gate.tick(wait=True, pr_number=number)
                posted = self.gate.store.posted(head)
                self.assertEqual(posted['state'], 'success')
                self.assertIn('dashboard pass', posted['description'])
                if mac:
                    self.assertIn('2 Linux-only tests skipped', posted['description'])
                else:
                    self.assertNotIn('Linux-only', posted['description'])

    def test_only_a_check_with_an_os_need_names_an_os(self):
        head = self.fx.open_pr(25, base.MAIN, {'router/x.py': 'x = 1\n'})
        gate = self.recording_gate()
        gate.tick(wait=True, pr_number=25)
        self.assertEqual(self.fx.states(head), ['pending', 'success'])
        placement = {argv[argv.index('--task') + 1]: argv[argv.index('--task') + 2:argv.index('--')]
                     for argv in self.heavy_calls}
        self.assertEqual(placement, {'cr-pr-gate-router': [], 'cr-pr-gate-router-mac': ['--os', 'darwin'],
                                     'cr-pr-gate-export': []})


if __name__ == '__main__':
    unittest.main()
