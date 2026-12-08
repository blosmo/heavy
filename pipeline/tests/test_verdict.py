"""Step 2: the verdict model (engine/verdict.py)."""
import unittest

from engine import verdict


def r(spec, result, tests=(), inherited=None):
    row = {'spec': spec, 'result': result, 'tests': list(tests)}
    if inherited is not None:
        row['inherited'] = list(inherited)
    return row


class Verdict(unittest.TestCase):
    def test_green(self):
        out = verdict.decide([r('a', 'passed'), r('b', 'passed')])
        self.assertEqual((out['verdict'], out['specs'], out['startsBisect']), ('green', 2, False))

    def test_flaky_and_quarantined(self):
        self.assertEqual(verdict.decide([r('a', 'flaky'), r('b', 'passed')])['verdict'], 'flaky')
        out = verdict.decide([r('a', 'failed', ['t'])], quarantine=['a'])
        self.assertEqual((out['verdict'], out['quarantined'], out['red']), ('flaky', ['a'], []))

    def test_red_outranks_infra(self):
        out = verdict.decide([r('a', 'failed', ['t1']), r('b', 'missing')], ['batch-shard-2: no result'])
        self.assertEqual(out['verdict'], 'red')
        self.assertEqual(out['red'], ['a'])
        self.assertEqual(out['infraClasses'], ['receipt-missing'])
        self.assertTrue(out['startsBisect'])

    def test_infra_never_starts_a_bisect(self):
        out = verdict.decide([r('a', 'flaky'), r('b', 'infra')])
        self.assertEqual((out['verdict'], out['startsBisect']), ('infra', False))

    def test_inherited(self):
        out = verdict.decide([r('a', 'failed', ['x'], inherited=['x']), r('b', 'flaky')])
        self.assertEqual((out['verdict'], out['inherited'], out['flaky']), ('inherited', ['a'], ['b']))
        # one new id on top of an inherited one is a new red
        out = verdict.decide([r('a', 'failed', ['x', 'y'], inherited=['x'])])
        self.assertEqual((out['verdict'], out['red'], out['failures']), ('red', ['a'], {'a': ['x', 'y']}))

    def test_same_spec_red_in_one_part_wins(self):
        out = verdict.decide([r('a', 'flaky'), r('a', 'failed', ['t'])])
        self.assertEqual((out['verdict'], out['flaky']), ('red', []))

    def test_bad_rows(self):
        with self.assertRaises(verdict.VerdictError):
            verdict.decide([{'spec': 'a', 'result': 'odd'}])

    def test_infra_classes(self):
        self.assertEqual(verdict.infra_class('tests (2): cancelled or timed out'), 'job-cancelled')
        self.assertEqual(verdict.infra_class('batch-shard-1: slow-vm: shard failed after 900 s'), 'slow-vm')
        self.assertEqual(verdict.infra_class('something new'), 'unclassified')

    def test_lease_classes_are_named_after_the_provider(self):
        for lease in ('cloudvm', 'lease1'):
            with self.subTest(lease=lease):
                self.assertEqual(verdict.infra_class('%s cap reached for today' % lease, lease), lease + '-cap')
                self.assertEqual(verdict.infra_class('start cap reached', lease), lease + '-cap')
                self.assertEqual(verdict.infra_class('launcher unreachable (502)', lease), lease + '-launcher')
                self.assertEqual(verdict.infra_class('tests (2): cancelled or timed out', lease), 'job-cancelled')
                names = [name for name, _ in verdict.infra_patterns(lease)]
                self.assertEqual(names[1:3], [lease + '-cap', lease + '-launcher'])
        self.assertEqual(verdict.infra_class('other cap reached', 'lease1'), 'unclassified')

    def test_the_lease_id_is_the_site_setting_and_a_missing_one_is_an_error(self):
        site = lambda runners: {'outside_runners': runners}
        self.assertEqual(verdict.lease_id(site({'lease_id': 'rig1'})), 'rig1')
        with self.assertRaisesRegex(KeyError, 'outside_runners.lease_id is missing'):
            verdict.lease_id(site({'allow_paid': False}))
        for bad in ('Bad-Id', '', 7):
            with self.assertRaisesRegex(ValueError, 'outside_runners.lease_id must be'):
                verdict.lease_id(site({'lease_id': bad}))

if __name__ == '__main__':
    unittest.main()
