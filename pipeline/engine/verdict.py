"""S4 verdict: one verdict model for every project.

Input is a batch report in the engine's row form; each project's legacy adapter builds it from the old
engine's raw results, so this module holds no project fact.

  rows: [{spec, result, tests?, inherited?, part?}]
    result: passed | failed | flaky | missing | infra
      failed  the file failed, and failed again on its one re-run (rules: verdict.failedFileReruns)
      flaky   the file failed, then passed on its re-run
      missing the file was planned and has no result
      infra   the runner could not give a result for the file (host lost, timeout before start, ...)
    tests: failing test ids; inherited: the ids that also fail at the base (red before this window)
  infrastructure: batch-level reasons (a shard without a result, a cancelled job, ...)
  quarantine: spec ids that a reviewed quarantine entry covers at the tested commit

Output classes, strongest first:
  red        at least one new failure (failed twice, not quarantined, not inherited). Starts bisect.
  infra      no new failure, and the batch is incomplete. Never starts a revert (rules: verdict.infraStartsRevert).
  inherited  every failure also fails at the base: nothing new to bisect.
  flaky      every failure passed on its re-run, or is quarantined.
  green      no failure.
A red outranks infra: a file that failed twice is a confirmed red whatever another shard did. This is
App's order (results.mjs); Web's tool ranks infra first; the shadow reports that difference
by its own name (verdict.order.infra-over-red) so the CI admin can decide it before the swap.
"""
import re

from . import projects
from .rules import get as rule


def lease_id(data=None):
    """The id that names the infra classes of this site's outside runner (`<id>-cap`, `<id>-launcher`): the site
    setting outside_runners.lease_id. The kits' infra class lists and the stored history use these names."""
    value = projects.site_config().get('outside_runners.lease_id', data=data)
    if not isinstance(value, str) or not re.fullmatch(r'[a-z][a-z0-9]{0,30}', value):
        raise ValueError('site setting outside_runners.lease_id must be a lower-case id, not %r' % (value,))
    return value


CLASSES = ('red', 'infra', 'inherited', 'flaky', 'green')
RESULTS = ('passed', 'failed', 'flaky', 'missing', 'infra')


def lease_patterns(lease):
    """The two infra classes of the lease provider `lease` (`<id>-cap`, `<id>-launcher`)."""
    return [
        (lease + '-cap', re.compile(r'\b' + re.escape(lease) + r' cap reached|start cap reached|no capacity|backlog full|overage_cap', re.I)),
        (lease + '-launcher', re.compile(r'launcher (?:unreachable|fetch failed)|operation was aborted due to timeout|fetch failed', re.I)),
    ]


# Infrastructure classes, with the names the App kit publishes (infra.mjs), so readers of the verdict
# check keep working. Order matters: the first match names the class.
PLANNED_MISSING = ('receipt-missing', re.compile(r'^(?:[^:]+: )?no result for planned file ', re.I))
OTHER_PATTERNS = [
    ('machine-silent', re.compile(r'machine_silent|wrote nothing for|machine_stopped_without_report|'
                                  r'runner_exited_without_report|machine_fault', re.I)),
    ('runner-missing', re.compile(r'no runner|runner (?:was )?(?:not found|missing|offline)|lost communication with the server',
                                  re.I)),
    ('job-cancelled', re.compile(r'\bcancelled\b|cancelled or timed out', re.I)),
    ('test-process-signal', re.compile(r'test-process-signal', re.I)),
    ('copy-in', re.compile(r'copy-in (?:failed|timeout)|rsync .*copy-in|sync failed', re.I)),
    ('copy-back', re.compile(r'copy-back FAILED|rsync exit 12', re.I)),
    ('ssh-lost', re.compile(r'ssh transport unavailable|kex_exchange_identification|Connection (?:reset|closed) by .* port|'
                            r'rsync exit 255|Permission denied \(publickey\)|Could not read from remote repository|host-lost',
                            re.I)),
    ('exit-98', re.compile(r'exit(?:ed|=| code)? ?98\b', re.I)),
    ('exit-137-oom', re.compile(r'exit(?:ed|=| code)? ?137\b|OOMKilled|Killed process|out of memory', re.I)),
    ('exit-255', re.compile(r'exit(?:ed|=| code)? ?255\b', re.I)),
    ('enospc', re.compile(r'ENOSPC|no space left on device', re.I)),
    ('missing-dependency', re.compile(r'npm ci failed|Cannot find module|ERR_MODULE_NOT_FOUND|command not found', re.I)),
    ('node-mismatch', re.compile(r'must run on Node|node version mismatch|engine "node" is incompatible', re.I)),
    ('slow-vm', re.compile(r'slow-vm|slow shard|more than [\d.]+x (?:its )?typical|same host as the slow attempt', re.I)),
    ('timeout-no-output', re.compile(r'timed out|no output for|idle timeout', re.I)),
    ('receipt-missing', re.compile(r'no result|no test report|incomplete test report|without a heavy proof|missing receipt|'
                                   r'result directory .* absent|did not report|without a complete result|'
                                   r'did not produce a complete verdict', re.I)),
    ('client-disconnect', re.compile(r'client disconnected|terminating job', re.I)),
    ('art-sync', re.compile(r'art sync', re.I)),
]


def infra_patterns(lease=None):
    """The infra classes in match order, the lease classes named after `lease` (None: this site's lease_id())."""
    return [PLANNED_MISSING, *lease_patterns(lease or lease_id()), *OTHER_PATTERNS]


def infra_class(reason, lease=None):
    for name, pattern in infra_patterns(lease):
        if pattern.search(str(reason or '')):
            return name
    return 'unclassified'


class VerdictError(ValueError):
    pass


def _check(rows):
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('spec'), str) or row.get('result') not in RESULTS:
            raise VerdictError('a row needs spec and result in ' + ', '.join(RESULTS) + ': ' + repr(row)[:200])


def decide(rows, infrastructure=(), quarantine=()):
    """The batch verdict. Pure: the same input always gives the same output."""
    _check(rows)
    if rule('verdict.infraStartsRevert'):
        raise VerdictError('rules.json: verdict.infraStartsRevert must stay false')
    quarantine = set(quarantine)
    reasons = list(infrastructure)
    red, inherited, flaky, quarantined, missing, infra_specs = set(), set(), set(), set(), set(), set()
    failures = {}
    for row in rows:
        spec, result = row['spec'], row['result']
        if result == 'flaky':
            flaky.add(spec)
        elif result == 'missing':
            missing.add(spec)
        elif result == 'infra':
            infra_specs.add(spec)
        elif result == 'failed':
            tests = [t for t in row.get('tests') or [] if isinstance(t, str)]
            known = set(row.get('inherited') or [])
            if spec in quarantine:
                quarantined.add(spec)
            elif known and (set(tests) <= known if tests else '*' in known):
                inherited.add(spec)
            else:
                red.add(spec)
                failures.setdefault(spec, sorted(set(failures.get(spec, [])) | set(tests)))
    # A spec that failed twice in one part and passed in another stays red: two failures are evidence.
    inherited -= red
    flaky -= red | inherited | quarantined
    reasons += ['no result for planned file ' + spec for spec in sorted(missing)]
    reasons += [spec + ': infrastructure' for spec in sorted(infra_specs - red)]
    if red:
        verdict = 'red'
    elif reasons:
        verdict = 'infra'
    elif inherited:
        verdict = 'inherited'
    elif flaky or quarantined:
        verdict = 'flaky'
    else:
        verdict = 'green'
    return {
        'verdict': verdict,
        'red': sorted(red),
        'inherited': sorted(inherited),
        'flaky': sorted(flaky),
        'quarantined': sorted(quarantined),
        'infrastructure': reasons,
        'infraClasses': sorted({infra_class(reason) for reason in reasons}),
        'failures': {spec: failures[spec] for spec in sorted(failures)},
        'specs': len({row['spec'] for row in rows}),
        'startsBisect': verdict == 'red',
    }
