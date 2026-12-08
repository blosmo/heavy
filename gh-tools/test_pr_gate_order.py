"""An exact revert can run while the PR pool is busy."""
import concurrent.futures
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import gate_order
import test_pr_gate as base

MAIN = base.MAIN
FIRST_GATES = (485, 480, 487)
REVERT = 488


def wait_for(predicate, what):
    deadline = time.monotonic() + 20
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError('timed out waiting for ' + what)
        time.sleep(0.01)


class Repo:
    """A local repository with main and the commit helpers a revert test needs."""

    def __init__(self, root):
        self.work = Path(root)
        base.git(self.work, 'init', '-q', '-b', MAIN)
        self.commit({'README': 'main\n'}, 'base')

    def commit(self, files, message, remove=()):
        for name, text in files.items():
            (self.work / name).write_text(text)
        for name in remove:
            (self.work / name).unlink()
        base.git(self.work, 'add', '-A')
        base.git(self.work, 'commit', '-q', '-m', message)
        return base.git(self.work, 'rev-parse', 'HEAD')

    def git(self, *args, check=True, text=True):
        result = subprocess.run(['git', '-C', str(self.work), *args], capture_output=True, text=text)
        if check and result.returncode:
            raise RuntimeError(result.stderr)
        return result.stdout.strip() if result.returncode == 0 else None

    def merge_tree(self, head):
        return self.git('merge-tree', '--write-tree', MAIN, head).split()[0]


class RevertProofTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = repo = Repo(folder.name)
        self.landed = repo.commit({'never_sync.py': 'x = 1\n'}, 'fix(heavy): never_sync')
        repo.commit({'other.py': 'y = 1\n'}, 'later work on main')

    def branch(self, name, start=MAIN):
        base.git(self.repo.work, 'checkout', '-q', '-b', name, start)
        self.addCleanup(base.git, self.repo.work, 'checkout', '-q', '-f', MAIN)

    def reverted(self, head):
        return gate_order.reverted(self.repo.git, MAIN, head, self.repo.merge_tree(head))

    def test_an_exact_revert_is_proved_by_its_tree_even_from_an_older_main(self):
        self.branch('revert', self.landed)
        base.git(self.repo.work, 'revert', '--no-edit', self.landed)
        self.assertEqual(self.reverted(base.git(self.repo.work, 'rev-parse', 'HEAD')), self.landed)

    def test_a_revert_that_changes_more_gets_no_priority(self):
        self.branch('fake')
        head = self.repo.commit({'extra.py': 'z = 1\n'}, f'Revert "never_sync"\n\nThis reverts commit {self.landed}.',
                                remove=['never_sync.py'])
        self.assertIsNone(self.reverted(head))

    def test_a_title_or_a_commit_that_is_not_on_main_is_no_proof(self):
        self.branch('claims')
        title_only = self.repo.commit({}, 'Revert "fix(heavy): never_sync"', remove=['never_sync.py'])
        self.assertIsNone(self.reverted(title_only))
        side = self.repo.commit({'side.py': 's\n'}, 'side work')
        base.git(self.repo.work, 'revert', '--no-edit', side)
        self.assertIsNone(self.reverted(base.git(self.repo.work, 'rev-parse', 'HEAD')))

class RevertFirstGateTest(unittest.TestCase):
    setUp = base.PrGateTest.setUp
    new_gate = base.PrGateTest.new_gate

    def open_revert(self, number, commit):
        base.git(self.fx.work, 'checkout', '-q', '-f', '--detach', self.fx.head(MAIN))
        base.git(self.fx.work, 'revert', '--no-edit', commit)
        head = base.git(self.fx.work, 'rev-parse', 'HEAD')
        base.git(self.fx.work, 'push', '-q', '-f', str(self.fx.origin), head + ':refs/pull/%d/head' % number)
        self.fx.prs[number] = {'number': number, 'base': {'ref': MAIN, 'repo': {'id': 42}},
                               'head': {'sha': head, 'ref': 'pr-%d' % number, 'repo': {'id': 42}},
                               'user': {'login': 'Worker'}, 'updated_at': '2026-01-25T23:34:11Z'}
        self.fx.activity['refs/heads/pr-%d' % number] = [{'after': head, 'actor': {'login': 'Worker'}}]
        return head

    def test_a_revert_starts_while_pr_gates_wait(self):
        landed = self.fx.commit_tree(MAIN, self.fx.head(MAIN), {'never_sync.txt': 'x = 1\n'})
        heads = {number: self.fx.open_pr(number, MAIN, {f'pr{number}.txt': 'x\n'})
                 for number in FIRST_GATES}
        heads[REVERT] = self.open_revert(REVERT, landed)
        started, lock = [], threading.Lock()

        def heavy(suite, inputs, attempt, pr_number, stop=None):
            with lock:
                started.append(pr_number)
            return {'verdict': 'pass'}

        with mock.patch.object(base.pr_gate, 'log') as log:
            gate = self.new_gate()
            release, asked = threading.Event(), []
            self.addCleanup(release.set)
            busy = [threading.Event() for _ in range(base.pr_gate.SUITE_WORKERS)]
            for event in busy:
                gate.suite_pool.submit(lambda event=event: (event.set(), release.wait()))
            self.assertTrue(all(event.wait(10) for event in busy))
            suite_future = gate.suite_future

            def ask(suite, inputs, pr_number, *rest, **kwargs):
                with lock:
                    asked.append(pr_number)
                return suite_future(suite, inputs, pr_number, *rest, **kwargs)

            with mock.patch.object(gate, 'heavy', side_effect=heavy), mock.patch.object(gate, 'suite_future', ask):
                gate.tick()
                waiting = FIRST_GATES
                wait_for(lambda: len(asked) >= 2 * len(waiting), 'the PR gates to ask for their suites')
                revert = base.gate_future(gate, heads[REVERT])
                try:
                    verdict = revert.result(timeout=10)
                except concurrent.futures.TimeoutError:
                    verdict = 'still waiting behind the PR work'
                self.assertEqual(verdict, 'success')
                self.assertFalse([number for number in started if number in waiting], 'a PR suite ran before the revert')
                wait_for(lambda: all(asked.count(number) == 2 for number in waiting), 'every PR gate to ask for its suites')
                release.set()
                for number in waiting:
                    self.assertEqual(base.gate_future(gate, heads[number]).result(timeout=20), 'success')
        prs = [number for number in started if number is not None]
        self.assertEqual(prs[:2], [REVERT, REVERT])
        self.assertEqual(set(prs[2:]), set(FIRST_GATES))
        self.assertIn(mock.call(f'{heads[REVERT][:12]} reverts {landed[:12]} on main exactly: it runs before PR work'),
                      log.call_args_list)


if __name__ == '__main__':
    unittest.main()
