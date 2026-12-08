"""`cli.py batch`: the merge batch (merge_batch.py, the one batch engine) on a branch of a local Git checkout.

1. The suites of .ci/factory.json run at the branch tip, once for the window of first-parent landings since the last
   green commit: --last-green, else the --state-file. With neither, the window reaches back to the root.
2. Green or flaky: the --state-file records the tip, and nothing is sent.
3. Red: the engine runs the red suites again at the tip and at the window base, bisects the window by failing
   test, confirms the culprit beside its parent and plans its revert with the culprit parent's revert policy (a
   suite that a commit's own .ci/factory.json lacks is absent there). With --apply-revert the revert commit is made
   as the tip's only child and every batch suite runs on it; only a green result lands it on the branch. --push
   lands it on the remote first, and only when the remote branch is the tested tip or already this revert (a
   lease, never a plain force).
4. Each red outcome is handed back through router/notify.py (merge_batch.deliver) as a text and a JSON event:
     reverted   the revert landed and the branch is green again
     batch_red  the culprit and its revert are known; nothing changed (no --apply-revert)
     escalated  no safe revert; `reason` says why. Nothing was pushed.
   An incomplete batch (verdict infra) and a git error are escalated too. The hook is --hook-cmd (a command, split
   like a shell line but never run by one), --hook-url (a webhook), --notify-adapter, else the site setting
   notify.adapter, else stdout. The --state-file keeps a handback until it is delivered: the next run only
   re-sends it.

exit codes: 0 green or nothing new, 1 error or a handback that was not delivered, 2 config invalid, 3 red
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from engine import bisect, config, revert, verdict
from engine.tree import GitTree, TreeError
import merge_batch

PLACES = ('darwin', 'linux', 'git')


class Escalate(Exception):
    """No safe revert: the message is the reason in the handback."""


def git(repo, *args, env=None):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, timeout=300, env=env)
    if result.returncode:
        raise RuntimeError('git %s: %s' % (' '.join(args[:2]), result.stderr.strip()[:300]))
    return result.stdout.strip()


def local_attempt(cwd, argv, timeout, log):
    """merge_batch's attempt without Heavy: the command after `--` of the Heavy argv, in a plain copy of its --ref
    (or in cwd, the folder of a suite with trees), with its -e variables. (exit, job None, infra reason or None)."""
    command, flags = argv[argv.index('--') + 1:], argv[:argv.index('--')]
    env = dict(os.environ, **dict(flags[i + 1].split('=', 1) for i, flag in enumerate(flags) if flag == '-e'))
    with tempfile.TemporaryDirectory(prefix='tree-') as work:
        try:
            if '--ref' in flags:
                sha = flags[flags.index('--ref') + 1]
                archive = subprocess.Popen(['git', '-C', str(cwd), 'archive', sha], stdout=subprocess.PIPE)
                subprocess.run(['tar', '-x', '-C', work], stdin=archive.stdout, check=True, timeout=600)
                archive.stdout.close()
                if archive.wait(timeout=60):
                    return None, None, 'git archive %s: exit %d' % (sha[:12], archive.returncode)
                cwd = work
            with log.open('w') as stream:
                return subprocess.run(command, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL, timeout=timeout).returncode, None, None
        except subprocess.TimeoutExpired:
            return None, None, 'timed out after %d s' % timeout
        except (OSError, subprocess.SubprocessError) as error:
            return None, None, '%s: %s' % (type(error).__name__, str(error)[:200])


class LocalForge:
    """`cli.py batch`: no GitHub. Statuses go nowhere; the revert lands on the branch (LocalBatch.publish)."""
    mode = 'local'

    def __init__(self, args):
        self.args = args

    def post_status(self, sha, state, description):
        return False


class LocalBatch(merge_batch.Batch):
    """The engine with a local publish: the revert commit passes every batch suite, then lands on the branch."""

    def __init__(self, *args):
        super().__init__(*args)
        self.workers = max(1, self.forge.args.parallel)

    def revert_specs(self, record):
        return sorted(self.suites)

    def open_revert(self, record, done):
        plan = record['recovery']['plan']
        if plan.get('confirm'):
            return {'outcome': 'held: a person confirms this revert: ' + '; '.join(plan['pathClass']['reasons'])}
        if not self.forge.args.apply_revert:
            return {'outcome': 'not applied'}
        try:
            return super().open_revert(record, done)
        except (Escalate, RuntimeError, OSError, subprocess.SubprocessError) as error:
            return {**done, 'outcome': 'held: %s: %s' % (type(error).__name__, str(error)[:300])}

    def publish(self, record, commit):
        args, out = self.forge.args, {'commit': commit, 'pushed': False}
        try:
            note = land(self.repo, args.branch, record['tip'], commit, args.remote, args.push, out)
        except Escalate as error:
            return {**out, 'outcome': 'held: %s' % error}
        return {**out, 'outcome': 'landed on %s%s' % ('%s/%s' % (args.remote, args.branch) if args.push
                                                       else args.branch, note)}


def land(repo, branch, old, new, remote, push, out):
    """Move the branch from the tested tip `old` to its child `new`. Every check runs before the push. The push
    lands only when the remote branch is exactly `old`, or already `new` (a run that died after its push: the
    revert commit is the same on every run). Once it lands, the revert has landed: a local checkout that then
    cannot move is a note, not an escalation."""
    if git(repo, 'rev-list', '--parents', '-n', '1', new).split()[1:] != [old]:
        raise Escalate('the revert %s is not a direct child of the tested tip %s' % (new[:12], old[:12]))
    if git(repo, 'rev-parse', 'refs/heads/' + branch) != old:
        raise Escalate('%s moved during the batch; the revert %s did not land' % (branch, new[:12]))
    listing = git(repo, 'worktree', 'list', '--porcelain')
    checked_out = [block.split('\n')[0][len('worktree '):] for block in listing.split('\n\n')
                   if 'branch refs/heads/%s' % branch in block.split('\n')]
    if checked_out and git(checked_out[0], 'status', '--porcelain', '--untracked-files=no'):
        raise Escalate('the checkout %s of %s has uncommitted changes; the revert %s did not land' % (
            checked_out[0], branch, new[:12]))
    if push:
        remote_now = git(repo, 'ls-remote', remote, 'refs/heads/' + branch).split()[:1]
        if remote_now != [new]:
            result = subprocess.run(['git', '-C', str(repo), 'push', '--porcelain',
                                     '--force-with-lease=refs/heads/%s:%s' % (branch, old), remote,
                                     '%s:refs/heads/%s' % (new, branch)], capture_output=True, text=True, timeout=300)
            if result.returncode:
                raise Escalate('%s/%s is not at the tested tip %s, or refused the push: %s' % (
                    remote, branch, old[:12], (result.stderr.strip() or result.stdout.strip())[:300]))
        out['pushed'] = True
    try:
        if checked_out:
            git(checked_out[0], 'merge', '--ff-only', '--quiet', new)
        else:
            git(repo, 'update-ref', 'refs/heads/' + branch, new, old)
    except RuntimeError as error:
        if not push:
            raise Escalate('the local %s did not move to the revert %s: %s' % (branch, new[:12], error))
        return '; the local %s did not move (%s): run git pull --ff-only' % (branch, str(error)[:200])
    return ''


def route_of(args):
    """The handback route (merge_batch.deliver) of the hook options."""
    if args.hook_cmd:
        route = {'adapter': 'argv', 'argv': shlex.split(args.hook_cmd), 'cwd': str(args.repo)}
    elif args.hook_url:
        route = {'adapter': 'webhook', 'url': args.hook_url}
    elif args.notify_adapter:
        route = {'adapter': args.notify_adapter}
    else:
        try:
            route = {'adapter': merge_batch.router_module('notify').adapter_name() or 'stdout'}
        except (OSError, ValueError):
            route = {'adapter': 'stdout'}
    return {**route, 'timeout_s': args.hook_timeout, 'target': args.notify_target or args.branch}


def hand_back(args, event):
    receipt = merge_batch.deliver(route_of(args), event, event['event'], event.get('handback', {}).get('attempts', 0))
    print('handback %s: %s%s' % (receipt['target'], 'delivered' if receipt['status'] == 'delivered' else
                                 'NOT delivered', ' (%s)' % receipt['error'] if receipt['error'] else ''),
          file=sys.stderr)
    event['handback'] = {key: receipt[key] for key in ('status', 'at', 'attempts', 'target', 'error')}
    return receipt['status'] == 'delivered'


def read_state(path):
    return json.loads(Path(path).read_text()) if path and Path(path).is_file() else {}


def write_state(path, branch, green, pending=None):
    """{branch, green, pending}: the last green commit, and a handback that was not delivered yet."""
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=target.parent, delete=False) as stream:
        json.dump({'branch': branch, 'green': green, 'pending': pending}, stream, indent=2, sort_keys=True)
        stream.write('\n')
    os.replace(stream.name, target)


def event_of(args, repo, record, out):
    """The handback of a batch that is not green: the engine's event of its record, else an escalation."""
    found = merge_batch.handback_event(record)
    if found is None:
        found = {'event': 'escalated', 'reason': record.get('retry') or 'the batch is %s: %s' % (
            record['verdict'], '; '.join(record.get('infrastructure') or []) or 'no new failure')}
    done = (record.get('recovery') or {}).get('revert') or {}
    event = merge_batch.handback_data(record, found, repo=str(repo), branch=args.branch,
                                      verdict=record['verdict'], pushed=bool(done.get('pushed')),
                                      proof=str(out / 'report.json'))
    if event['event'] != 'reverted':
        event['revert_commit'] = None
    if event['culprit']:
        event['culprit_subject'] = git(repo, 'log', '-1', '--format=%s', event['culprit'])
    return event


def command(args):
    repo = Path(args.repo).resolve()
    tip = git(repo, 'rev-parse', '--verify', 'refs/heads/%s^{commit}' % args.branch)
    cfg, problems = config.validate(GitTree(str(repo), tip))
    if problems:
        for p in problems:
            print('%s %s: %s' % (p['code'], p['at'], p['message']), file=sys.stderr)
        return 2
    state = read_state(args.state_file)
    if state.get('pending'):
        print('re-sending the %s handback that was not delivered' % state['pending']['event'], flush=True)
        if not hand_back(args, state['pending']):
            write_state(args.state_file, state.get('branch'), state.get('green'), state['pending'])
            return 1
        write_state(args.state_file, state.get('branch'), state.get('green'))
        return 3
    last_green = args.last_green or state.get('green')
    last_green = git(repo, 'rev-parse', '--verify', last_green + '^{commit}') if last_green else None
    if last_green == tip:
        print('nothing new: %s %s is the last green commit' % (args.branch, tip[:12]))
        return 0
    if last_green and subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', tip, last_green]).returncode == 0:
        print('nothing new: %s %s is behind the last green commit %s; run git pull --ff-only' % (
            args.branch, tip[:12], last_green[:12]))
        return 0
    out = Path(args.out or tempfile.mkdtemp(prefix='heavy-batch-')).resolve()
    out.mkdir(parents=True, exist_ok=True)
    project = SimpleNamespace(name=cfg['project'], checkout=str(repo), branch=args.branch, github=None, handback=None,
                              state=tempfile.mkdtemp(prefix='run-', dir=out))
    attempt = merge_batch.heavy_attempt if args.runner == 'heavy' else local_attempt
    print('batch %s %s: runner %s, proof %s' % (args.branch, tip[:12], args.runner, out), flush=True)
    try:
        record = merge_batch.tick(project, 'refs/heads/' + args.branch, last_green, LocalForge(args), attempt,
                                  engine=LocalBatch)
    except (Escalate, TreeError, ValueError, RuntimeError, OSError, subprocess.SubprocessError, bisect.BisectError,
            revert.RevertError, verdict.VerdictError) as error:
        record = {'project': cfg['project'], 'id': 'batch-' + tip[:12], 'tip': tip, 'verdict': 'error', 'red': [],
                  'retry': '%s: %s' % (type(error).__name__, str(error)[:300])}
    if record['verdict'] in ('green', 'flaky', 'covered'):
        write_state(args.state_file, args.branch, tip)
        (out / 'report.json').write_text(json.dumps({'event': 'green', 'proof_detail': record}, indent=2,
                                                    sort_keys=True) + '\n')
        print('%s: %s %s' % (record['verdict'], args.branch, tip[:12]))
        return 0
    event = event_of(args, repo, record, out)
    (out / 'report.json').write_text(json.dumps({**event, 'proof_detail': record, 'completedAt': datetime.now(
        timezone.utc).isoformat()}, indent=2, sort_keys=True) + '\n')
    green = event['revert_commit'] or last_green
    write_state(args.state_file, args.branch, green, event)
    print(merge_batch.summary(event), flush=True)
    if not hand_back(args, event):
        write_state(args.state_file, args.branch, green, event)
        return 1
    write_state(args.state_file, args.branch, green)
    return 3


def arguments(p):
    p.add_argument('--repo', default='.', help='the Git checkout (default: here)')
    p.add_argument('--branch', default='main', help='the branch whose tip is tested; its local ref is used')
    p.add_argument('--last-green', help='the newest commit known green (default: the state file, else the root)')
    p.add_argument('--state-file', help='a JSON file that keeps the last green commit between runs')
    p.add_argument('--runner', choices=['local', 'heavy'], default='local')
    p.add_argument('--parallel', type=int, default=1, help='suites and bisect probes that run at the same time')
    p.add_argument('--out', help='the folder for logs and report.json (default: a new temporary folder)')
    p.add_argument('--apply-revert', action='store_true', help='commit, test and land the revert of the culprit')
    p.add_argument('--push', action='store_true', help='also push the revert to --remote (never with force)')
    p.add_argument('--remote', default='origin')
    p.add_argument('--hook-cmd', help='the handback command: {text}, {json}, {target}, {channel} are replaced')
    p.add_argument('--hook-url', help='the handback webhook: it gets a POST of {channel, target, text, data}')
    p.add_argument('--hook-timeout', type=float, default=600)
    p.add_argument('--notify-adapter', help='stdout, webhook, argv or a module name (default: notify.adapter)')
    p.add_argument('--notify-target', help='the target of the handback (default: the branch)')
    p.set_defaults(func=command)
