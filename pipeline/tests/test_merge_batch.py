"""The merge batch: one record per batch at the newest tip, from the factory file's batch suites."""
import dataclasses
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from engine import config, projects
from engine.tree import FolderTree
import merge_batch

ROOT = Path(__file__).resolve().parents[2]
HEAVY = (ROOT / '.ci' / 'factory.json').is_file()

FACTORY = {
    'version': 2, 'project': 'example', 'type': 'batch', 'owner': {'name': 'Example'},
    'repo': {'branch': 'main', 'intake': 'pull-request', 'merge': 'merge-commit'},
    'toolchain': {'python': '/usr/bin/python3'},
    'gate': {'budgetSeconds': 300,
             'checks': [{'id': 'fast', 'run': ['/bin/sh', 'run.sh', '--fast'], 'when': 'always', 'seconds': 60}]},
    'batch': {'suites': [
        {'id': 'full', 'run': ['/bin/sh', 'run.sh'], 'timeoutSeconds': 600, 'needs': ['darwin']},
        {'id': 'lint', 'run': ['/bin/sh', 'lint.sh'], 'timeoutSeconds': 60},
    ]},
    'flakes': {'quarantineFile': '.ci/quarantine.json'},
    'revert': {'neverAuto': [], 'confirmOnly': []},
    'release': {'driver': 'external', 'select': 'green-batch-head'},
}


class Heavy:
    """Stands in for Heavy: answers each run from a queue of (exit, infra reason) per suite id."""

    def __init__(self):
        self.calls, self.answers, self.folders = [], {}, []

    def __call__(self, repo, argv, timeout, log):
        self.calls.append(argv)
        self.folders.append((Path(repo), sorted(str(p.relative_to(repo)) for p in Path(repo).rglob('*')
                                                if '.git' not in p.parts)))
        suite = {'run.sh': 'full', 'lint.sh': 'lint'}.get(argv[-1], argv[-1].split('.')[0])
        code, infra, *output = (self.answers.get(suite) or [(0, None)]).pop(0)
        log.write_text('output of %s\n%s' % (argv[-1], ''.join(output)))
        return code, 'job-%d' % len(self.calls), infra


class Repo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / 'repo'
        self.repo.mkdir()
        self.git('init', '-qb', 'main')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 't@localhost')
        (self.repo / '.ci').mkdir()
        (self.repo / '.ci' / 'factory.json').write_text(json.dumps(FACTORY))
        (self.repo / '.ci' / 'quarantine.json').write_text('[]')
        for name in ('run.sh', 'lint.sh'):
            (self.repo / name).write_text('exit 0\n')
        self.seed = self.commit('seed')
        self.origin = root / 'origin.git'
        subprocess.check_call(['git', 'init', '-q', '--bare', str(self.origin)])
        self.git('remote', 'add', 'origin', str(self.origin))
        self.project = projects.Project(name='example', github='owner/example', repo_id=1, branch='main', gate='heavy',
                                        resources={}, checkout=str(self.repo), state=str(root / 'state'), cfg={},
                                        verified='refs/heads/verified')
        self.heavy = Heavy()
        self.forge = Forge()

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.repo), *args], text=True).strip()

    def commit(self, message):
        (self.repo / 'landing').write_text(message)
        self.git('add', '-A')
        self.git('commit', '-qm', message)
        return self.git('rev-parse', 'HEAD')

    def verified(self, ref='refs/heads/verified'):
        listed = subprocess.check_output(['git', '-C', str(self.origin), 'for-each-ref', '--format=%(objectname)',
                                          ref], text=True).strip()
        return listed or None


class MergeBatch(Repo):
    def tick(self, ref='main'):
        return merge_batch.tick(self.project, ref, self.seed, self.forge, attempt=self.heavy)

    def test_one_batch_covers_every_landing_since_the_last_verdict(self):
        self.commit('a')
        tip = self.commit('b')
        record = self.tick()
        self.assertEqual((record['verdict'], record['tip'], record['base'], record['landings']),
                         ('green', tip, self.seed, 2))
        self.assertEqual(record['mode'], 'live')
        self.assertEqual(len(self.heavy.calls), 2)
        full, lint = sorted(self.heavy.calls, key=lambda argv: argv[-1] != 'run.sh')
        self.assertEqual(full[:4], ['heavy', '--lane', 'batch', '--os'])
        self.assertIn('darwin', full)
        self.assertNotIn('--os', lint)
        for argv in (full, lint):
            self.assertEqual(argv[argv.index('--ref') + 1], tip)
            self.assertEqual(argv[argv.index('--task') + 1], 'example-merge-' + tip)
        saved = json.loads((Path(self.project.state) / 'batches' / (tip + '.json')).read_text())
        self.assertEqual(saved['verdict'], 'green')
        for row in saved['rows']:
            self.assertEqual([Path(path).read_text() for path in row['logs']],
                             ['output of %s.sh\n' % ('run' if row['spec'] == 'full' else 'lint')])

        self.assertEqual(self.tick()['verdict'], 'covered')
        self.assertEqual(len(self.heavy.calls), 2)
        newer = self.commit('c')
        record = self.tick()
        self.assertEqual((record['tip'], record['base'], record['landings']), (newer, tip, 1))

    def test_a_failure_counts_only_when_its_rerun_fails_too(self):
        tip = self.commit('a')
        self.heavy.answers = {'full': [(1, None), (0, None)]}
        record = self.tick()
        self.assertEqual((record['verdict'], record['flaky']), ('flaky', ['full']))
        self.assertEqual(len(self.heavy.calls), 3)

        self.commit('b')
        self.heavy.answers = {'full': [(1, None), (1, None)]}
        record = self.tick()
        self.assertEqual((record['verdict'], record['red'], record['startsBisect']), ('red', ['full'], True))
        self.assertEqual(record['base'], tip)

    def test_a_red_tip_is_not_run_again_while_main_does_not_move(self):
        tip = self.commit('a')
        self.heavy.answers = {'full': [(1, None), (1, None)]}
        self.assertEqual(self.tick()['verdict'], 'red')
        calls = len(self.heavy.calls)
        saved = (Path(self.project.state) / 'batches' / (tip + '.json')).read_text()
        self.heavy.answers = {'full': [(1, None), (1, None)]}
        self.assertEqual(self.tick()['verdict'], 'red')
        self.assertEqual(len(self.heavy.calls), calls, 'the red tip ran its suites again')
        self.assertEqual((Path(self.project.state) / 'batches' / (tip + '.json')).read_text(), saved)

        newer = self.commit('b')
        self.heavy.answers = {}
        record = self.tick()
        self.assertEqual((record['verdict'], record['tip'], record['base'], record['landings']),
                         ('green', newer, self.seed, 2))

    def test_a_red_row_names_the_tests_that_failed_in_either_run(self):
        self.commit('a')
        self.heavy.answers = {'full': [
            (1, None, 'FAIL: test_floor (test_gate_paths.GatePaths)\n'
                      'ERROR: test_names (test_fleet_config.NoNames.test_names)\n'),
            (1, None, 'FAIL: test_floor (test_gate_paths.GatePaths)\n'),
        ]}
        record = self.tick()
        full = next(row for row in record['rows'] if row['spec'] == 'full')
        self.assertEqual(full['tests'], ['test_fleet_config.NoNames.test_names', 'test_gate_paths.GatePaths.test_floor'])
        self.assertEqual(record['failures'], {'full': full['tests']})

    def test_a_red_row_names_node_tests_that_failed(self):
        tip = self.commit('a')
        tap = 'not ok 1 - adds up  \t\n  ---\nok 2 - fine\nnot ok 3 - later # TODO not yet\n'
        self.heavy.answers = {'full': [(1, None, tap), (1, None, 'not ok 1 - adds up\n')]}
        self.tick()
        saved = json.loads((Path(self.project.state) / 'batches' / (tip + '.json')).read_text())
        full = next(row for row in saved['rows'] if row['spec'] == 'full')
        self.assertEqual(full['tests'], ['node:adds up'])
        self.assertEqual(saved['failures'], {'full': ['node:adds up']})

    def test_a_suite_with_trees_runs_on_the_branch_tips_it_names(self):
        self.git('checkout', '-qb', 'side')
        (self.repo / 'side.txt').write_text('side')
        self.git('add', '-A')
        self.git('commit', '-qm', 'side')
        side = self.git('rev-parse', 'HEAD')
        self.git('push', '-q', 'origin', 'side')
        self.git('fetch', '-q', 'origin')
        self.git('checkout', '-q', 'main')
        factory = json.loads(json.dumps(FACTORY))
        factory['batch']['suites'] += [
            {'id': 'export', 'run': ['/bin/sh', 'export.sh'], 'trees': {'.side': 'side'}, 
             'timeoutSeconds': 60}]
        (self.repo / '.ci' / 'factory.json').write_text(json.dumps(factory))
        (self.repo / 'export.sh').write_text('exit 0\n')
        tip = self.commit('a')
        self.heavy.answers = {'export': [(1, None), (0, None)]}
        record = self.tick()
        self.assertEqual(record['verdict'], 'flaky')
        rows = {row['spec']: row for row in record['rows']}
        self.assertEqual(rows['export']['trees'], {'.side': side})
        self.assertNotIn('trees', rows['full'])
        seen = {argv[-1]: (argv, folder, files) for argv, (folder, files) in zip(self.heavy.calls, self.heavy.folders)}
        argv, folder, files = seen['export.sh']
        self.assertNotIn('--ref', argv)
        self.assertEqual(argv[argv.index('--task') + 1], 'example-merge-' + tip)
        self.assertIn('.side/side.txt', files)
        self.assertIn('export.sh', files)
        self.assertNotIn('.side/export.sh', files)
        self.assertFalse(folder.exists(), 'the tree copy is removed after the row')
        argv, folder, _ = seen['run.sh']
        self.assertEqual((argv[argv.index('--ref') + 1], folder), (tip, self.repo))

    def test_a_batch_suite_cannot_put_another_branch_in_place_of_the_tip(self):
        # Review B2: such a suite tests the other branch, so a bisect over the tip's landings blames them.
        factory = json.loads(json.dumps(FACTORY))
        factory['batch']['suites'][1]['trees'] = {'.': 'side'}
        (self.repo / '.ci' / 'factory.json').write_text(json.dumps(factory))
        self.commit('a')
        with self.assertRaisesRegex(ValueError, 'invalid factory config'):
            self.tick()
        self.assertEqual(self.heavy.calls, [])

    def test_a_tree_branch_that_origin_lacks_is_an_infra_row(self):
        factory = json.loads(json.dumps(FACTORY))
        factory['batch']['suites'][1]['trees'] = {'.side': 'missing'}
        (self.repo / '.ci' / 'factory.json').write_text(json.dumps(factory))
        self.commit('a')
        record = self.tick()
        self.assertEqual(record['verdict'], 'infra')
        self.assertEqual(len(self.heavy.calls), 1)

    def test_an_infra_result_leaves_the_window_open_for_the_next_tick(self):
        tip = self.commit('a')
        self.heavy.answers = {'lint': [(None, 'timed out after 60 s')]}
        record = self.tick()
        self.assertEqual(record['verdict'], 'infra')
        self.assertEqual(len(self.heavy.calls), 2)
        record = self.tick()
        self.assertEqual((record['verdict'], record['tip']), ('green', tip))

    def test_an_unplaceable_need_and_an_invalid_config_refuse_the_tick(self):
        with self.assertRaises(ValueError):
            merge_batch.heavy_argv({'id': 'x', 'needs': ['browser'], 'run': ['true']}, 'a' * 40, 'task')
        (self.repo / '.ci' / 'factory.json').write_text('{}')
        self.commit('broken')
        with self.assertRaises(ValueError):
            self.tick()
        self.assertEqual(self.heavy.calls, [])

    def test_only_a_green_or_flaky_batch_moves_verified(self):
        first = self.commit('a')
        self.assertEqual(self.tick()['verified'], {'ref': 'refs/heads/verified', 'sha': first, 'moved': True, 'behind': 0})
        self.assertEqual(self.verified(), first)
        self.assertEqual(self.tick()['verified']['moved'], False)

        self.commit('b')
        self.heavy.answers = {'full': [(1, None), (1, None)]}
        self.assertEqual(self.tick()['verdict'], 'red')
        self.assertEqual(self.verified(), first)

        self.commit('c')
        self.heavy.answers = {'lint': [(None, 'timed out after 60 s')]}
        self.assertEqual(self.tick()['verdict'], 'infra')
        self.heavy.answers = {'full': [(None, 'job cancelled')]}
        record = self.tick()
        self.assertEqual(record['verdict'], 'infra')
        self.assertEqual((self.verified(), record['verified']['behind']), (first, 2))

        revert = self.commit('revert b')
        self.heavy.answers = {'full': [(1, None), (0, None)]}
        record = self.tick()
        self.assertEqual((record['verdict'], record['verified']['moved']), ('flaky', True))
        self.assertEqual(self.verified(), revert)

    def test_a_green_on_an_older_tip_does_not_move_verified_back(self):
        older = self.commit('a')
        newer = self.commit('b')
        self.tick()
        self.assertEqual(self.verified(), newer)
        record = self.tick(older)
        self.assertEqual((record['verdict'], record['tip']), ('green', older))
        self.assertEqual(record['verified'], {'ref': 'refs/heads/verified', 'sha': newer, 'moved': False, 'behind': None})
        self.assertEqual(self.verified(), newer)

    def test_a_push_that_failed_is_made_by_the_next_tick(self):
        tip = self.commit('a')
        away = self.origin.with_name('away.git')
        self.origin.rename(away)
        record = self.tick()
        self.assertEqual((record['verdict'], record['verified']['moved']), ('green', False))
        self.assertIn('error', record['verified'])
        away.rename(self.origin)
        record = self.tick()
        self.assertEqual((record['verdict'], record['verified']['moved']), ('covered', True))
        self.assertEqual(self.verified(), tip)

    def test_the_batch_fast_forwards_verified_and_no_longer_writes_the_shadow_ref(self):
        shadow = self.commit('a')
        self.git('push', '-q', 'origin', '%s:refs/heads/verified-shadow' % shadow)
        tip = self.commit('b')
        self.assertEqual(self.tick()['verified'], {'ref': 'refs/heads/verified', 'sha': tip, 'moved': True, 'behind': 0})
        self.assertEqual((self.verified(), self.verified('refs/heads/verified-shadow')), (tip, shadow))

    def test_a_project_without_a_verified_ref_gets_none_written(self):
        self.project = dataclasses.replace(self.project, verified=None)
        self.commit('a')
        self.assertNotIn('verified', self.tick())
        self.assertEqual(self.git('ls-remote', 'origin'), '')

    def test_verified_starts_at_the_initial_green_commit(self):
        self.commit('a')
        self.heavy.answers = {'full': [(1, None), (1, None)]}
        self.assertEqual(self.tick()['verdict'], 'red')
        self.assertEqual(self.verified(), self.seed)


class GateHome(Repo):
    def test_main_fetches_and_runs_with_the_gate_home(self):
        # The CI admin decision H: the unit's own git fetch ran without credentials under the user manager's home.
        seen = {}

        def tick(project, ref, green, forge):
            seen['tick'] = os.environ['HOME']
            return {'verdict': 'covered'}

        def load(name, fetch):
            seen['fetch'] = (os.environ['HOME'], fetch)
            return self.project
        with mock.patch.object(merge_batch, 'gate_home', return_value='/gate/home'), \
                mock.patch.dict(os.environ, {'HOME': '/elsewhere'}), \
                mock.patch.object(merge_batch.projects, 'load', load), mock.patch.object(merge_batch, 'tick', tick), \
                mock.patch('builtins.print'):
            self.assertEqual(merge_batch.main(['--project', 'x', '--ref', 'origin/main', '--initial-green', 'x']), 0)
        self.assertEqual(seen, {'fetch': ('/gate/home', True), 'tick': '/gate/home'})

    def test_the_gate_home_is_the_site_setting(self):
        with tempfile.TemporaryDirectory() as temp:
            site = Path(temp) / 'site.json'
            site.write_text(json.dumps({'paths': {'gate_home': '/abs/gate'}}))
            with mock.patch.dict(os.environ, {'COMPUTE_SITE_CONFIG': str(site)}):
                sys.modules.pop('site_config', None)
                self.assertEqual(merge_batch.gate_home(), '/abs/gate')
            sys.modules.pop('site_config', None)

    def test_gate_home_io_failure_exits_75(self):
        with mock.patch.object(merge_batch, 'gate_home', side_effect=OSError('site unavailable')), \
                mock.patch('builtins.print'):
            code = merge_batch.main(['--project', 'x', '--ref', 'origin/main', '--initial-green', 'x'])
        self.assertEqual(code, 75)


class GatePublisher(unittest.TestCase):
    """W05: a revert PR merges on a ci-cd/gate status only when the site's gate_publisher posted it; any account
    with write access can post the context."""

    def gate(self, posts):
        """GitHub.gate over the commit statuses `posts` ((login, state), oldest first) as GitHub serves them: the
        list endpoint newest first with each creator, the combined endpoint the newest one with no creator."""
        newest = [{'context': 'ci-cd/gate', 'state': state, 'creator': {'login': login}}
                  for login, state in reversed(posts)]

        def body(argv):
            if argv[2].split('?')[0].endswith('/statuses'):
                return json.dumps(newest)
            return json.dumps({'statuses': [dict(row, creator=None) for row in newest[:1]]})

        with tempfile.TemporaryDirectory() as temp:
            site = Path(temp) / 'site.json'
            site.write_text(json.dumps({'gate_publisher': 'Gate-Bot'}))
            with mock.patch.dict(os.environ, {'COMPUTE_SITE_CONFIG': str(site)}), \
                    mock.patch.object(subprocess, 'check_output', lambda argv, **kw: body(argv)), \
                    mock.patch.object(subprocess, 'run',
                                      lambda argv, **kw: subprocess.CompletedProcess(argv, 0, body(argv), '')):
                return merge_batch.GitHub(Path(temp), 'o/r').gate('a' * 40)

    def test_a_newer_success_by_another_login_leaves_the_publisher_failure(self):
        self.assertEqual(self.gate([('gate-bot', 'failure'), ('mallory', 'success')]), 'failure')

    def test_the_publisher_success_counts_in_any_letter_case(self):
        self.assertEqual(self.gate([('mallory', 'failure'), ('gate-bot', 'success')]), 'success')

    def test_without_a_publisher_status_the_gate_is_pending(self):
        self.assertEqual(self.gate([('mallory', 'success')]), 'pending')
        self.assertEqual(self.gate([]), 'pending')


class TurnWait(unittest.TestCase):
    """A real process stands in for heavy: it waits for its project's merge-batch turn, then writes its host into
    HEAVY_ATTEMPT_FILE and runs."""
    FAKE = (
        'import json, os, sys, time\n'
        'wait, run = float(sys.argv[1]), float(sys.argv[2])\n'
        'time.sleep(wait)\n'
        'path = os.environ["HEAVY_ATTEMPT_FILE"]\n'
        'json.dump({"schema": 1, "job": "j1", "host": "mac"}, open(path + ".tmp", "w"))\n'
        'os.replace(path + ".tmp", path)\n'
        'time.sleep(run)\n'
        'json.dump({"schema": 1, "job": "j1", "host": "mac", "terminal": True, "attempt_class": "command",\n'
        '           "command_exit": 0}, open(path + ".tmp", "w"))\n'
        'os.replace(path + ".tmp", path)\n')

    def attempt(self, wait, run, timeout):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / 'heavy.py'
            fake.write_text(self.FAKE)
            return merge_batch.heavy_attempt(tmp, [sys.executable, str(fake), str(wait), str(run)], timeout,
                                             Path(tmp) / 'suite.log', poll=0.05)

    def test_a_suite_that_waits_for_its_turn_longer_than_its_timeout_still_runs(self):
        self.assertEqual(self.attempt(wait=1.0, run=0.1, timeout=0.5), (0, 'j1', None))

    def test_a_suite_that_runs_over_its_timeout_on_its_host_is_infra(self):
        self.assertEqual(self.attempt(wait=0.1, run=5, timeout=0.5), (None, None, 'timed out after 0 s on its host'))


class Wake(unittest.TestCase):
    """--wake: the request of the PR gate (gh-tools/batch_wake.py) is dropped only after a tick that settled."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.request = Path(tmp.name) / 'batch.request'
        self.claimed = Path(tmp.name) / 'batch.request.taken'
        self.sleeps = []

    def serve(self, codes, during=None):
        ticks = []

        def run():
            ticks.append(json.loads(self.claimed.read_text())['sha'])
            if during:
                during.pop(0)()
            return codes.pop(0)
        return merge_batch.serve_wake(self.request, run, sleep=self.sleeps.append), ticks

    def write(self, sha):
        self.request.write_text(json.dumps({'sha': sha, 'why': 'landing'}))

    def test_a_request_written_while_a_tick_waits_for_its_turn_gets_its_own_tick(self):
        self.write('a')
        code, ticks = self.serve([0, 0], during=[lambda: self.write('b'), lambda: None])
        self.assertEqual((code, ticks), (0, ['a', 'b']))
        self.assertFalse(self.request.exists() or self.claimed.exists())

    def test_a_busy_or_infra_tick_keeps_the_claim_and_runs_again(self):
        self.write('a')
        code, ticks = self.serve([75, 75, 1])
        self.assertEqual((code, ticks, self.sleeps), (1, ['a', 'a', 'a'], [merge_batch.WAKE_RETRY_S] * 2))
        self.assertFalse(self.claimed.exists())

    def test_unexpected_gate_home_failure_keeps_the_claim_and_retries(self):
        self.write('a')
        serve_wake = merge_batch.serve_wake

        def sleep(seconds):
            self.sleeps.append(seconds)
            self.assertFalse(self.request.exists())
            self.assertEqual(json.loads(self.claimed.read_text())['sha'], 'a')

        with mock.patch.dict(os.environ, {'HOME': '/elsewhere'}), \
                mock.patch.object(merge_batch, 'gate_home', side_effect=[RuntimeError('site unavailable'), '/gate/home']), \
                mock.patch.object(merge_batch.projects, 'load'), \
                mock.patch.object(merge_batch, 'tick', return_value={'verdict': 'covered'}), \
                mock.patch.object(merge_batch, 'serve_wake',
                                  side_effect=lambda request, run: serve_wake(request, run, sleep=sleep)), \
                mock.patch('sys.stderr'), mock.patch('builtins.print'):
            code = merge_batch.main(['--project', 'x', '--ref', 'origin/main', '--initial-green', 'x',
                                     '--dry-run', '--wake', str(self.request)])
        self.assertEqual((code, self.sleeps), (0, [merge_batch.WAKE_RETRY_S]))
        self.assertFalse(self.claimed.exists())

    def test_a_claim_that_a_stopped_service_left_is_served_first(self):
        self.claimed.write_text(json.dumps({'sha': 'a', 'why': 'landing'}))
        code, ticks = self.serve([0])
        self.assertEqual((code, ticks), (0, ['a']))

    def test_no_request_runs_no_tick(self):
        self.assertEqual(self.serve([]), (0, []))


@unittest.skipUnless(HEAVY, "tests Heavy's own project file and tests/run.sh")
class HeavyBatchPlacement(unittest.TestCase):
    def test_batch_suites_allow_every_eligible_host(self):
        cfg, problems = config.validate(FolderTree(ROOT), 'heavy')
        self.assertEqual(problems, [])
        for suite in cfg['batch']['suites']:
            argv = merge_batch.heavy_argv(suite, 'a' * 40, 'heavy-merge-' + 'a' * 40)
            flags = argv[:argv.index('--')]
            self.assertNotIn('--avoid-host', flags, suite['id'])


class Forge:
    """Stands in for GitHub: records pushes, PRs, merges, closes and statuses; `fail` names a call that raises
    once; `pulls` and `gates` answer PR and ci-cd/gate reads (default: open, the pushed head, gate pending)."""
    mode = 'live'

    def __init__(self):
        self.calls, self.fail, self.pulls, self.gates, self.heads = [], None, {}, {}, {}

    def act(self, kind, *args):
        if self.fail == kind:
            self.fail = None
            raise subprocess.CalledProcessError(1, 'gh api')
        self.calls.append((kind, *args))

    def push(self, commit, branch):
        self.act('push', commit, branch)
        self.heads[branch] = commit

    def open_pr(self, branch, base, title, body):
        self.act('pr', branch, base, title, body)
        number = 11 + len([call for call in self.calls if call[0] == 'pr' and call[1] != branch])
        self.heads[number] = self.heads[branch]
        return number

    def pull(self, number):
        return {'state': 'open', 'merged': False, 'head': self.heads[number], 'mergeable': True,
                **self.pulls.get(number, {})}

    def gate(self, sha):
        return self.gates.get(sha, 'pending')

    def merge(self, number, sha, method, message):
        self.act('merge', number, sha, method, message)

    def close_pr(self, number, comment):
        self.act('close', number, comment)

    def post_status(self, sha, state, description):
        self.act('status', sha, state, description)
        return True


class TreeHeavy(Heavy):
    """Fails `full` at a commit with the unittest ids that the commit's fails.txt lists, once `answers` has no
    queued answer for it. Safe for probes that run at the same time."""

    def __init__(self, repo):
        super().__init__()
        self.repo = repo

    def __call__(self, repo, argv, timeout, log):
        if argv[-1] != 'run.sh' or self.answers.get('full'):
            return super().__call__(repo, argv, timeout, log)
        self.calls.append(argv)
        commit = argv[argv.index('--ref') + 1]
        listed = subprocess.run(['git', '-C', str(self.repo), 'show', commit + ':fails.txt'],
                                capture_output=True, text=True).stdout.split()
        log.write_text(''.join('FAIL: %s (%s)\n' % (test.rsplit('.', 1)[1], test.rsplit('.', 1)[0]) for test in listed))
        return (1 if listed else 0), 'job-%d' % len(self.calls), None


class LiveRepo(Repo):
    def setUp(self):
        super().setUp()
        self.heavy = TreeHeavy(self.repo)
        self.forge = Forge()

    def tick(self, ref='main'):
        return merge_batch.tick(self.project, ref, self.seed, attempt=self.heavy, forge=self.forge)

    def land(self, number, fails=None):
        self.git('checkout', '-qb', 'pr%d' % number)
        (self.repo / ('change%d' % number)).write_text(str(number))
        if fails is not None:
            (self.repo / 'fails.txt').write_text('\n'.join(fails) + '\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'change %d' % number)
        self.git('checkout', '-q', 'main')
        self.git('merge', '-q', '--no-ff', '-m', 'Merge pull request #%d from someone/pr%d' % (number, number),
                 'pr%d' % number)
        return self.git('rev-parse', 'HEAD')

    def kinds(self):
        return [call[0] for call in self.forge.calls]


class LiveBatch(LiveRepo):
    def test_a_red_batch_confirms_bisects_and_opens_one_revert_pr(self):
        self.land(1)
        culprit = self.land(2, ['test_gate.Paths.test_floor'])
        tip = self.land(3)
        record = self.tick()
        recovery = record['recovery']
        self.assertEqual((record['verdict'], record['mode'], recovery['confirm']['confirmed']), ('red', 'live', True))
        self.assertEqual(([c['sha'] for c in recovery['culprits']], recovery['culprits'][0]['pr'], recovery['action']),
                         ([culprit], 2, 'revert'))
        self.assertEqual(recovery['bisect']['statuses'], {'full::test_gate.Paths.test_floor': 'culprit'})
        self.assertEqual(self.kinds(), ['push', 'pr', 'status'])
        _, commit, branch = self.forge.calls[0]
        _, head, base, title, body = self.forge.calls[1]
        self.assertEqual((head, base, branch), (branch, 'main', 'revert/batch-' + culprit[:12]))
        self.assertEqual(title, 'revert: #2 (red batch example-merge-%s)' % tip)
        self.assertIn('git revert -m 1 %s' % culprit, body)
        self.assertEqual(self.forge.calls[2], ('status', tip, 'failure', 'red full: culprit #2; revert #11'))
        self.git('checkout', '-q', '--detach', tip)
        self.git('revert', '--no-edit', '-m', '1', culprit)
        self.assertEqual(self.git('rev-parse', commit + '^{tree}'), self.git('rev-parse', 'HEAD^{tree}'))
        self.assertEqual(self.git('log', '-1', '--format=%B', commit), self.git('log', '-1', '--format=%B', 'HEAD'))
        self.assertEqual(self.git('rev-parse', commit + '^'), tip)
        self.git('checkout', '-q', 'main')

        runs = len(self.heavy.calls)
        newer = self.land(4)
        record = self.tick()
        self.assertEqual((record['verdict'], record['tip']), ('inherited', newer))
        self.assertNotIn('recovery', record)
        self.assertEqual(len(self.heavy.calls), runs + 3, 'the batch runs once; no confirm, no bisect')
        self.assertEqual(self.forge.calls[-1][2], 'failure')

    def test_a_failure_of_the_base_is_told_apart_from_the_new_culprit(self):
        (self.repo / 'fails.txt').write_text('test_old.Old.test_old\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'an initial green that was red')
        self.seed = self.git('rev-parse', 'HEAD')
        culprit = self.land(1, ['test_old.Old.test_old', 'test_new.New.test_new'])
        self.land(2, ['test_old.Old.test_old', 'test_new.New.test_new'])
        recovery = self.tick()['recovery']
        self.assertEqual(recovery['bisect']['statuses'], {'full::test_new.New.test_new': 'culprit',
                                                          'full::test_old.Old.test_old': 'pre-existing'})
        self.assertEqual(([c['sha'] for c in recovery['culprits']], recovery['action']), ([culprit], 'revert'))

    def test_two_culprits_are_recorded_and_not_reverted(self):
        self.land(1, ['test_a.A.test_a'])
        tip = self.land(2, ['test_a.A.test_a', 'test_b.B.test_b'])
        record = self.tick()
        self.assertEqual((record['recovery']['action'], record['recovery']['reason']), ('record', 'cannot separate #1, #2'))
        self.assertEqual(self.forge.calls, [('status', tip, 'failure', 'red full: cannot separate #1, #2; no revert')])

    def test_a_red_that_does_not_repeat_on_the_confirm_run_is_not_bisected(self):
        tip = self.land(1)
        self.heavy.answers = {'full': [(1, None, 'FAIL: test_x (test_y.Y)\n'), (1, None, 'FAIL: test_x (test_y.Y)\n'),
                                       (0, None)]}
        record = self.tick()
        self.assertEqual((record['recovery']['confirm']['confirmed'], record['recovery']['bisect']['probes'],
                          record['recovery']['verdict']), (False, [], 'unresolved'))
        self.assertEqual(len(self.heavy.calls), 5, 'batch: full twice, lint; confirm: full at the tip and the base')
        self.assertEqual(self.forge.calls, [('status', tip, 'failure', 'red full, not repeated on the confirm run; no revert')])

    def test_every_live_step_happens_once_across_failures_and_restarts(self):
        self.land(1, ['test_a.A.test_a'])
        self.forge.fail = 'pr'
        with self.assertRaises(subprocess.CalledProcessError):
            self.tick()
        runs = len(self.heavy.calls)
        saved = json.loads((Path(self.project.state) / 'batches' / (self.git('rev-parse', 'main') + '.json')).read_text())
        self.assertIn('bisect', saved['recovery'])
        self.forge.fail = 'status'
        with self.assertRaises(subprocess.CalledProcessError):
            self.tick()
        record = self.tick()
        self.assertEqual(len(self.heavy.calls), runs, 'no suite ran again')
        self.assertEqual(self.kinds(), ['push', 'push', 'pr', 'status'])
        self.assertEqual(record['recovery']['revert']['pr'], 11)
        self.tick()
        self.assertEqual(self.kinds(), ['push', 'push', 'pr', 'status'])

    def test_an_infra_confirm_or_probe_is_run_again_by_the_next_tick(self):
        self.land(1)
        tip = self.land(2, ['test_a.A.test_a'])
        cancelled, heavy = [], self.heavy

        def attempt(repo, argv, timeout, log):
            if cancelled and cancelled[0] in log.name:
                return None, 'job-x', 'job cancelled'
            return heavy(repo, argv, timeout, log)
        tick = lambda: merge_batch.tick(self.project, 'main', self.seed, attempt=attempt, forge=self.forge)
        cancelled[:] = ['-confirm-']
        record = tick()
        self.assertEqual(('confirm' in record['recovery'], self.forge.calls), (False, []))
        self.assertIn('confirm', record['retry'])
        cancelled[:] = ['-probe-']
        record = tick()
        self.assertEqual(('bisect' in record['recovery'], self.forge.calls), (False, []))
        self.assertIn('probe', record['retry'])
        cancelled[:] = []
        record = tick()
        self.assertEqual((record['recovery']['action'], self.kinds()), ('revert', ['push', 'pr', 'status']))
        self.assertEqual(record['tip'], tip)

    def test_the_red_suites_of_a_confirm_run_at_the_same_time(self):
        self.land(1, ['test_a.A.test_a'])
        self.heavy.answers = {'lint': [(1, None, 'FAIL: test_b (test_b.B)\n')] * 6}
        both, heavy = threading.Barrier(2, timeout=10), self.heavy

        def attempt(repo, argv, timeout, log):
            if '-confirm-' in log.name and log.name.endswith('-a1.log'):
                both.wait()
            return heavy(repo, argv, timeout, log)
        record = merge_batch.tick(self.project, 'main', self.seed, attempt=attempt, forge=self.forge)
        self.assertEqual((record['red'], record['recovery']['confirm']['confirmed']), (['full', 'lint'], True))

    def test_a_green_batch_posts_success_once(self):
        tip = self.land(1)
        self.forge.fail = 'status'
        with self.assertRaises(subprocess.CalledProcessError):
            self.tick()
        self.assertEqual(self.tick()['verdict'], 'covered')
        self.tick()
        self.assertEqual(self.forge.calls, [('status', tip, 'success', 'green: 1 landing')])

    def test_a_dry_run_makes_the_revert_commit_and_saves_no_live_step(self):
        self.land(1, ['test_a.A.test_a'])
        tip = self.git('rev-parse', 'main')
        dry = merge_batch.DryForge()
        record = merge_batch.tick(self.project, 'main', self.seed, attempt=self.heavy, forge=dry)
        commit = record['recovery']['revert']['commit']
        self.assertEqual(self.git('rev-parse', commit + '^'), tip)
        self.assertEqual([next(iter(action)) for action in dry.actions], ['push', 'pr', 'status'])
        self.assertEqual((record['mode'], record['recovery']['action']), ('dry', 'revert'))
        self.assertFalse(Path(self.project.state).exists(), 'a dry run writes nothing into the live state folder')
        self.assertEqual(self.git('ls-remote', 'origin'), '')
        self.assertEqual(record['verified'], {'ref': 'refs/heads/verified', 'sha': None, 'moved': False,
                                              'dry': self.seed})


class Settle(LiveRepo):
    """ of squash reverts, the revert PR's life and the settle limits."""

    def squash_repo(self):
        factory = json.loads(json.dumps(FACTORY))
        factory['repo']['merge'] = 'squash'
        (self.repo / '.ci' / 'factory.json').write_text(json.dumps(factory))
        self.seed = self.commit('seed that squashes')

    def squash(self, number, fails=None):
        (self.repo / ('change%d' % number)).write_text(str(number))
        if fails is not None:
            (self.repo / 'fails.txt').write_text('\n'.join(fails) + '\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'feat: change %d (#%d)' % (number, number))
        return self.git('rev-parse', 'HEAD')

    def reverted(self):
        """A red window of #1 (innocent) and #2 (the culprit), its revert a change open."""
        self.squash_repo()
        self.squash(1)
        culprit = self.squash(2, ['test_a.A.test_a'])
        record = self.tick()
        self.assertEqual((record['recovery']['action'], record['recovery']['revert']['pr']), ('revert', 11))
        return record, culprit

    def test_a_squash_culprit_gets_the_commit_that_git_revert_makes(self):
        record, culprit = self.reverted()
        commit, tip = record['recovery']['revert']['commit'], record['tip']
        self.assertIn('This PR is `git revert %s`' % culprit, self.forge.calls[1][4])
        self.git('checkout', '-q', '--detach', tip)
        self.git('revert', '--no-edit', culprit)
        self.assertEqual(self.git('rev-parse', commit + '^{tree}'), self.git('rev-parse', 'HEAD^{tree}'))
        self.assertEqual(self.git('log', '-1', '--format=%B', commit), self.git('log', '-1', '--format=%B', 'HEAD'))
        self.git('checkout', '-q', 'main')

    def test_the_batch_merges_its_revert_pr_once_the_pr_gate_is_green(self):
        record, culprit = self.reverted()
        commit = record['recovery']['revert']['commit']
        self.tick()
        self.assertNotIn('merge', self.kinds(), 'gate pending: wait')
        self.forge.gates[commit] = 'success'
        self.tick()
        merges = [call for call in self.forge.calls if call[0] == 'merge']
        self.assertEqual([call[1:4] for call in merges], [(11, commit, 'squash')])
        self.assertIn('This reverts commit %s.' % culprit, merges[0][4])
        self.assertEqual(self.forge.calls[-1], ('status', record['tip'], 'failure',
                                                'red full: culprit #2; revert #11 merged'))
        self.tick()
        self.assertEqual(len([call for call in self.forge.calls if call[0] == 'merge']), 1, 'merged once')

    def test_a_red_gate_a_conflict_an_edited_head_or_a_hand_close_holds_main_red(self):
        for pull, gate, outcome in (({}, 'failure', 'held: its ci-cd/gate is failure'),
                                    ({'mergeable': False}, 'success', 'held: it conflicts with main'),
                                    ({'head': 'f' * 40}, 'success', 'held: its head is not the batch revert commit'),
                                    ({'state': 'closed'}, 'success', 'held: closed by hand')):
            with self.subTest(outcome=outcome):
                self.setUp()
                record, _ = self.reverted()
                self.forge.pulls[11] = pull
                self.forge.gates[record['recovery']['revert']['commit']] = gate
                self.tick()
                self.tick()
                self.assertEqual([call[0] for call in self.forge.calls if call[0] in ('merge', 'close', 'pr', 'push')],
                                 ['push', 'pr'], 'no merge, no close, no second PR, no push on top')
                self.assertEqual(self.forge.calls[-1], ('status', record['tip'], 'failure',
                                                        'red full: culprit #2; revert #11 ' + outcome))

    def test_a_stale_revert_pr_is_closed_when_main_is_green_again(self):
        record, culprit = self.reverted()
        (self.repo / 'fails.txt').write_text('')
        self.squash(3)                                  # a fix on top: the batch at #3 is green
        self.assertEqual(self.tick()['verdict'], 'green')
        closes = [call for call in self.forge.calls if call[0] == 'close']
        self.assertEqual(len(closes), 1)
        self.assertIn('is green again', closes[0][2])
        self.assertNotIn('merge', self.kinds())

    def test_a_revert_is_not_opened_when_the_culprit_is_already_reverted(self):
        self.squash_repo()
        culprit = self.squash(1, ['test_a.A.test_a'])
        self.git('revert', '--no-edit', culprit)        # reverted by hand while the batch ran
        steps = merge_batch.Batch(self.project, self.repo, Path(self.project.state) / 'batches', None, {'batch': {'suites': []}},
                                  self.git('rev-list', '--first-parent', 'main').split(), None, self.forge, {})
        record = {'tip': culprit, 'recovery': {'culprits': [{'sha': culprit}]}}
        (Path(self.project.state) / 'batches').mkdir(parents=True)
        self.assertEqual(steps.stale(record), 'the culprit is already reverted on main')

    def test_a_closed_revert_pr_is_not_reused(self):
        forge = merge_batch.GitHub(self.repo, 'o/r')
        asked = []

        def gh(*args):
            asked.append(args)
            return [] if args[0].startswith('repos/o/r/pulls?') else {'number': 7}
        forge.gh = gh
        self.assertEqual(forge.open_pr('revert/batch-x', 'main', 't', 'b'), 7)
        self.assertEqual(asked[0], ('repos/o/r/pulls?state=open&head=o:revert/batch-x',))

    def test_the_probes_of_a_round_run_at_the_same_time_and_a_pair_check_names_the_culprit(self):
        for number in range(1, 5):
            self.land(number, ['test_a.A.test_a'] if number == 3 else None)
        tip = self.land(5)
        both, heavy, logs = threading.Barrier(3, timeout=10), self.heavy, []

        def attempt(repo, argv, timeout, log):
            logs.append(log.name)
            if '-probe-' in log.name and log.name.endswith('-a1.log') and len(set(n for n in logs if '-probe-' in n)) <= 3:
                both.wait()
            return heavy(repo, argv, timeout, log)
        record = merge_batch.tick(self.project, 'main', self.seed, attempt=attempt, forge=self.forge)
        recovery = record['recovery']
        self.assertEqual(recovery['bisect']['probes'][0]['round'], 1)
        self.assertEqual(len([p for p in recovery['bisect']['probes'] if p['round'] == 1]), 3)
        self.assertEqual((recovery['action'], recovery['culprits'][0]['pr']), ('revert', 3))
        self.assertNotEqual(record['tip'], recovery['culprits'][0]['sha'])

    def test_a_culprit_that_does_not_fail_again_beside_its_parent_is_unresolved(self):
        self.land(1)
        self.land(2, ['test_a.A.test_a'])
        self.land(3, ['test_a.A.test_a'])
        heavy = self.heavy

        def attempt(repo, argv, timeout, log):
            if '-pair-' in log.name:
                log.write_text('ok\n')
                return 0, 'job-pair', None
            return heavy(repo, argv, timeout, log)
        record = merge_batch.tick(self.project, 'main', self.seed, attempt=attempt, forge=self.forge)
        recovery = record['recovery']
        self.assertEqual((recovery['action'], recovery['verdict']), ('record', 'unresolved'))
        self.assertIn('did not fail again beside its parent', recovery['reason'])
        self.assertNotIn('push', self.kinds())

    def test_a_bisect_past_the_settle_limit_is_unresolved_and_holds(self):
        self.land(1)
        self.land(2, ['test_a.A.test_a'])
        self.land(3)
        completed_at = datetime(2026, 1, 4, 11, tzinfo=timezone.utc)
        with mock.patch.object(merge_batch, 'datetime', wraps=datetime) as clock, \
                mock.patch.object(merge_batch.time, 'time', return_value=completed_at.timestamp() + 3601):
            clock.now.return_value = completed_at
            record = merge_batch.tick(self.project, 'main', self.seed, attempt=self.heavy, forge=self.forge)
        recovery = record['recovery']
        self.assertEqual((recovery['action'], recovery['verdict'], recovery['reason']),
                         ('record', 'unresolved', 'unresolved after 60 min; hold'))
        self.assertEqual(self.kinds(), ['status'])


@unittest.skipUnless(HEAVY, "tests Heavy's own project file and tests/run.sh")
class RunEveryGroup(unittest.TestCase):
    def test_a_failing_group_does_not_hide_the_failures_of_later_groups(self):
        failing = 'import unittest\nclass T(unittest.TestCase):\n    def test_%s(self):\n        self.fail()\n'
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp)
            for folder, name in (('tests', 'test_deploy_a.py'), ('gh-tools', 'test_b.py'), ('pipeline/tests', 'test_c.py')):
                (tree / folder).mkdir(parents=True, exist_ok=True)
                (tree / folder / name).write_text(failing % name[5])
            (tree / 'pipeline' / 'tests' / '__init__.py').write_text('')
            (tree / 'tests' / 'run.sh').write_text((ROOT / 'tests' / 'run.sh').read_text())
            run = subprocess.run(['/bin/sh', 'tests/run.sh', '--fast'], cwd=tree, capture_output=True, text=True,
                                 timeout=120)
            log = tree / 'log'
            log.write_text(run.stderr)
            self.assertEqual(run.returncode, 1)
            self.assertEqual({test.rsplit('.', 1)[-1] for test in merge_batch.failed_tests(log)},
                             {'test_d', 'test_b', 'test_c'})


if __name__ == '__main__':
    unittest.main()
