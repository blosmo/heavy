"""The handback of the merge batch: each revert and each escalation goes to the command of the project's site row
`handback`, once per event, and the batch record keeps its delivery (rule R157, R158)."""
import dataclasses
import json
from pathlib import Path
import os
import sys
from unittest import mock

import merge_batch
from tests import test_domain2

EXAMPLE = Path(__file__).resolve().parents[2] / 'config' / 'site.example.json'

HOOK = '''import json, sys
with open(sys.argv[1], "a") as out:
    out.write(json.dumps({"target": sys.argv[2], "text": sys.argv[3], "data": json.loads(sys.argv[4])}) + "\\n")
'''


class Handback(test_domain2.Window):
    def setUp(self):
        super().setUp()
        site = mock.patch.dict(os.environ, {'COMPUTE_SITE_CONFIG': str(EXAMPLE)})
        site.start()
        self.addCleanup(site.stop)
        root = Path(self.project.state).parent
        (root / 'hook.py').write_text(HOOK)
        self.sent_file = root / 'sent.jsonl'
        self.route = {'target': 'room-1', 'adapter': 'argv', 'timeout_s': 30,
                      'argv': [sys.executable, str(root / 'hook.py'), str(self.sent_file), '{target}', '{text}', '{json}']}
        self.project = dataclasses.replace(self.project, handback=self.route)

    def sent(self):
        return [json.loads(line) for line in self.sent_file.read_text().splitlines()] if self.sent_file.exists() else []

    def test_a_revert_hands_back_its_culprit_pr_and_outcome(self):
        self.land(1)
        culprit = self.land(2, {'fail-2.txt': 'test_a.A.test_a\n'})
        tip = self.land(3)
        record = self.tick()
        revert = record['recovery']['revert']
        [opened] = self.sent()
        self.assertEqual((opened['target'], opened['data']['event'], opened['data']['culprit'], opened['data']['pr'],
                          opened['data']['revert_pr'], opened['data']['tip']), ('room-1', 'reverting', culprit, 2, 11, tip))
        self.assertIn('revert #11 is open', opened['text'])
        saved = self.saved(tip)['handback']
        self.assertEqual((saved['status'], saved['attempts'], saved['target'], saved['error'], saved['event']),
                         ('delivered', 1, 'room-1', None, 'reverting'))
        self.tick()
        self.assertEqual(len(self.sent()), 1, 'one handback per event')
        self.forge.gates[revert['commit']] = 'success'
        self.tick()
        merged = self.sent()[-1]
        self.assertEqual((merged['data']['event'], merged['data']['culprit'], merged['data']['revert_commit']),
                         ('reverted', culprit, revert['commit']))
        self.assertIn('revert #11 merged', merged['data']['reason'])
        self.assertEqual(self.saved(tip)['handback']['status'], 'delivered')

    def test_an_escalation_hands_back_why_a_person_must_act(self):
        self.land(1, {'fail-1.txt': 'test_a.A.test_a\n'})
        tip = self.land(2, {'fail-2.txt': 'test_b.B.test_b\n'})
        record = self.tick()
        self.assertEqual(record['recovery']['verdict'], 'two culprits')
        [sent] = self.sent()
        self.assertEqual((sent['data']['event'], sent['data']['tip']), ('escalated', tip))
        self.assertIn('cannot separate #1, #2', sent['data']['reason'])

    def test_a_confirm_only_revert_is_an_escalation(self):
        self.use_factory(confirmOnly=[{'glob': 'billing/**', 'reason': 'billing: a person must confirm'}])
        culprit = self.land(1, {'billing/rates.py': 'x', 'fail-1.txt': 'test_a.A.test_a\n'})
        self.tick()
        [sent] = self.sent()
        self.assertEqual((sent['data']['event'], sent['data']['culprit']), ('escalated', culprit))
        self.assertIn('confirm-only, a person merges revert #11', sent['data']['reason'])

    def test_a_failed_handback_is_kept_tried_again_and_never_blocks_the_revert(self):
        self.project = dataclasses.replace(self.project, handback={**self.route, 'argv': ['false']})
        tip = self.land(1, {'fail-1.txt': 'test_a.A.test_a\n'})
        record = self.tick()
        self.assertEqual(record['recovery']['revert']['pr'], 11, 'the revert PR opens anyway')
        self.assertIn('handback not delivered', record['retry'])
        saved = self.saved(tip)['handback']
        self.assertEqual((saved['status'], saved['attempts'], saved['error']), ('failed', 1, 'exit 1'))
        for _ in range(merge_batch.HANDBACK_TRIES + 2):
            self.tick()
        self.assertEqual(self.saved(tip)['handback']['attempts'], merge_batch.HANDBACK_TRIES)
        self.assertNotIn('retry', self.tick())
        self.project = dataclasses.replace(self.project, handback=self.route)
        self.forge.gates[record['recovery']['revert']['commit']] = 'success'
        self.tick()
        self.assertEqual([item['data']['event'] for item in self.sent()], ['reverted'], 'a new event is sent again')

    def test_a_project_without_a_handback_is_marked_unconfigured(self):
        self.project = dataclasses.replace(self.project, handback=None)
        tip = self.land(1, {'fail-1.txt': 'test_a.A.test_a\n'})
        self.assertNotIn('retry', self.tick())
        saved = self.saved(tip)['handback']
        self.assertEqual((saved['status'], saved['target'], saved['event']), ('unconfigured', None, 'reverting'))

    def test_a_green_batch_and_a_dry_run_hand_back_nothing(self):
        self.land(1)
        self.tick()
        self.land(2, {'fail-2.txt': 'test_a.A.test_a\n'})
        merge_batch.tick(self.project, 'main', self.seed, merge_batch.DryForge(), attempt=self.heavy)
        self.assertEqual(self.sent(), [])

    def test_the_text_is_three_plain_lines(self):
        data = {'event': 'escalated', 'project': 'p', 'branch': 'main', 'tip': 'a' * 40, 'failing_specs': ['full'],
                'culprit': 'b' * 40, 'culprit_subject': 'Merge `x`\nand more', 'pr': 7, 'revert_commit': None,
                'revert_pr': None, 'reason': 'x' * 900 + ' `y`'}
        text = merge_batch.summary(data)
        self.assertEqual(len(text.splitlines()), 3)
        self.assertNotIn('`', text)
        self.assertTrue(all(len(line) <= merge_batch.HANDBACK_LINE for line in text.splitlines()))
        self.assertTrue(text.startswith('heavy batch escalated: p main at aaaaaaaaaaaa'))

