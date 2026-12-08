"""Typed projections of host state for the private history export."""

from dataclasses import dataclass
from datetime import date
import hashlib
import re

from . import history


@dataclass(frozen=True)
class Index:
    key: object
    value: object


@dataclass(frozen=True)
class Digest:
    source: str


ID = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_./:@#+-]{0,199}')
SHA = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
DIGEST = re.compile(r'[0-9a-f]{64}')
JOB = re.compile(r'[0-9]{1,12}')
PR_LABEL = re.compile(r'PR [0-9]{1,10}:')
GATE_STATES = frozenset(('pending', 'rechecking', 'success', 'failure', 'error'))
VERDICTS = frozenset(('green', 'red', 'infra', 'flaky', 'inherited', 'quarantined', 'blocked', 'rolled-back', 'aborted', 'neutral', 'no_verdict'))
ATTEMPT_RESULTS = VERDICTS | {'failed', 'passed', 'reported', 'pass', 'fail', 'error', 'timeout', 'no_host', 'budget'}
RULE_MODES = frozenset(('off', 'log', 'shadow', 'enforce', 'live'))
STAGE_MODES = frozenset(('off', 'shadow', 'live'))
STAGE_NAMES = frozenset(('config', 'verdict', 'flakes', 'bisect', 'revert', 'release', 'batch', 'gate', 'land',
                         'planner', 'core', 'full', 'nightly', 'tip', 'unit'))
LANE_NAMES = frozenset(('batch', 'gate', 'hotfix', 'release', 'revert', 'work', 'default'))
LANE_NUMBERS = Index(LANE_NAMES, 'number')

POLICY_RULE = {
    'mode': RULE_MODES, 'budget_job_s_day': 'number', 'lanes': (LANE_NAMES,), 'factor': LANE_NUMBERS,
    'hosts': (ID,), 'charge': ID, 'pending': ID, 'self_demote': 'boolean', 'share_room': 'boolean',
    'load_factor': 'number', 'check_s': 'number', 'window_h': 'number', 'notify_timeout_s': 'number',
}

OVERFLOW_ROUTE = {
    'provider': ID, 'shapes': (ID,), 'lanes': LANE_NUMBERS, 'job': {'whole_host': 'boolean'},
    'when': {'home_fallback': 'boolean', 'local_refusals': (ID,), 'local_turn': 'boolean', 'policy_refusal': 'boolean'},
}
POLICY = {
    'mode': frozenset(('order', 'off', 'shadow', 'enforce', 'queue', 'fifo')),
    'overflow': frozenset(('queue', 'off', 'never', 'manual', 'auto')),
    'minis': (ID,), 'sampler': 'boolean',
    'fit': {'mode': RULE_MODES, 'enforce': {'mem': (ID,)}},
    'keep': {'enabled': 'boolean', 'max_hosts': 'number', 'max_s': 'number', 'pass_short': 'boolean'},
    'hold': {'enabled': 'boolean', 'lanes': (LANE_NAMES,), 'last': (ID,), 'max_hosts': 'number',
             'max_s': 'number', 'pass_short': 'boolean', 'pause_s': 'number'},
    'turns': {'backfill': 'boolean'},
    'whole': {'drain_max_s': 'number', 'group_max_s': 'number'},
    'restore': {'on_drop': 'boolean'},
    'lane_priority': {'age_to_work_s': LANE_NUMBERS, 'order': (LANE_NAMES,), 'order_by_host': Index(ID, (LANE_NAMES,))},
    'merge_batch': {'mode': frozenset(('off', 'shadow', 'live', 'fixed', 'serial', 'work_conserving')),
                    'max_parallel_projects': 'number', 'turn_stale_s': 'number'},
    'cpu_placement': {'busy_confirm': {'hosts': (ID,), 'resolution': 'number', 'samples': 'number', 'window_s': 'number'},
                      'running_batch_p90_fraction': 'number'},
    'placement': {'cloudvm_overflow': 'boolean', 'late_after_s': 'number', 'need_cap_by_lane': LANE_NUMBERS,
                  'turn_ttl_s_by_host': Index(ID, 'number'), 'warmup_s': 'number'},
    'room': {'keep_h': 'number', 'late_hosts': (ID,), 'mem_capacity_pct': 'number'},
    'sampler_limits': Index(ID, {'every_s': 'number', 'max_other_cpu': 'number',
                                 'max_self_pct': 'number', 'pause_s': 'number'}),
    'work_home_io': {'ci_full_avg60_pct': 'number', 'system_some_avg60_pct': 'number'},
    'cloudvm_cost': {'provider': ID},
    'overflow_providers': {
        'order': (ID,), 'decider': ID, 'paid_starts': frozenset(('never', 'manual', 'always')),
        'prefer': ({'for_s': 'number', 'lane': LANE_NAMES, 'provider': ID, 'shapes': (ID,), 'when': ID},),
        'rules': (OVERFLOW_ROUTE,),
        'providers': Index(ID, {
            'label': ID, 'limits': {'day_starts': 'number', 'max_running': 'number'},
            'cost': {'break_even_wait': 'boolean', 'default_extra_s': 'number', 'newest': 'number',
                     'scan_s': 'number', 'since': 'number', 'start_s': 'number'},
        }),
    },
    'rules': Index(ID, POLICY_RULE),
}

RED_ROWS = ({
    'id': ID, 'red_id': ID, 'project': ID, 'sha': SHA, 'commit': SHA, 'culprit': SHA, 'red_on': SHA,
    'spec': 'test', 'test': 'test', 'test_id': 'test', 'tests': ('test',),
    'owner': ID, 'owner_job': 'job', 'run': ID, 'batch': ID, 'batches': (ID,),
    'stage': STAGE_NAMES, 'at': 'timestamp', 'created_at': 'timestamp', 'updated_at': 'timestamp',
    'expires': 'timestamp', 'red_at': 'timestamp', 'closed': 'timestamp', 'resolved_at': 'timestamp',
    'state': frozenset(('open', 'closed', 'resolved', 'active', 'expired')),
    'classification': frozenset(('flaky', 'fixture', 'red', 'infra', 'masking')),
    'signature_sha256': Digest('signature'),
},)

FLAKE_ROW = {
    'schema': 'number', 'id': ID, 'project': ID, 'spec': 'test', 'test': 'test', 'test_id': 'test', 'tests': ('test',),
    'commit': SHA, 'sha': SHA, 'run': ID, 'run_attempt': 'job', 'batch': ID, 'owner_job': 'job',
    'at': 'timestamp', 'first_seen': 'timestamp', 'last_seen': 'timestamp', 'deadline': 'timestamp',
    'resolved_at': 'timestamp', 'expires': 'timestamp', 'count': 'number', 'fail_count': 'number',
    'pass_count': 'number', 'class': frozenset(('flaky', 'masking')),
    'state': frozenset(('open', 'closed', 'resolved', 'active', 'expired', 'quarantined')),
    'source': ID, 'resolution': frozenset(('fix-verified', 'infra-host-overload', 'single-flip-expired', 'not-reproduced-7d')),
}
ESCAPE_LEDGER = {
    'rows': Index(ID, dict(FLAKE_ROW, attempts=({
        'result': ATTEMPT_RESULTS, 'verdict': ATTEMPT_RESULTS, 'source': ID, 'batch': ID, 'attempt': 'number',
        'round': 'number', 'fresh': 'boolean', 'commit': SHA, 'sha': SHA, 'expected': SHA, 'seconds': 'number',
        'at': 'timestamp', 'test': 'test', 'tests': ('test',),
    },))),
    'quarantined': Index('test', 'timestamp'),
    'quarantine_prs': Index('test', 'pr'),
}

STAGE_DATA = {
    'observed': 'boolean', 'enabled': 'boolean', 'landed': SHA, 'verified': SHA,
    'limitSeconds': 'number', 'pendingSince': 'timestamp', 'endedAt': 'timestamp',
    'mode': STAGE_MODES, 'verdict': VERDICTS, 'last_verdict': VERDICTS, 'last_verdict_at': 'timestamp',
    'attempts': ({'at': 'timestamp', 'startedAt': 'timestamp', 'completedAt': 'timestamp',
                  'verdict': VERDICTS, 'result': ATTEMPT_RESULTS, 'sha': SHA, 'id': ID, 'decisive': 'boolean',
                  'seconds': 'number'},),
}
STAGE_METRICS = {
    'schema_version': 'number', 'at': 'number', 'window_s': 'number',
    'projects': Index(ID, {
        'main_red': {'since': 'timestamp', 'age_s': 'number', 'sha': SHA, 'verdict': VERDICTS},
        'main_red_observed': 'boolean', 'last_verdict': VERDICTS,
        'stages': Index(STAGE_NAMES, STAGE_DATA),
    }),
}
GATE_ROW = {'at': 'timestamp', 'description': PR_LABEL, 'state': GATE_STATES, 'suites': (ID,)}
GATE_INDEX = {'posted': Index(SHA, GATE_ROW)}

STATE_SCHEMAS = {
    'policy.json': POLICY,
    'owners.json': RED_ROWS,
    'flake-ledger.json': {'rows': Index(ID, FLAKE_ROW)},
    'escape-ledger.json': ESCAPE_LEDGER,
    'slo.json': STAGE_METRICS,
}


def schema_for(path, gate_days):
    if gate_days is not None:
        return GATE_INDEX
    return STATE_SCHEMAS.get(path.name)


def timestamp(value):
    if not isinstance(value, str) or not history.valid_text(value, 64):
        return None
    try:
        parsed = history.parse(value)
        if parsed.utcoffset() is not None:
            return history.iso(parsed)
    except (OverflowError, ValueError):
        pass
    return None


def try_scalar(value, spec, roots, counts):
    if spec == 'number':
        return history.number(value)
    if spec == 'boolean':
        return value if type(value) is bool else None
    if spec == 'job':
        return value if type(value) is int and 0 < value < 10**12 else try_scalar(value, JOB, roots, counts)
    if spec == 'timestamp':
        return timestamp(value)
    if type(value) is not str:
        return None
    if spec == 'test':
        return history.test_id(value, roots, counts)
    if spec == 'date':
        try:
            return value if date.fromisoformat(value).isoformat() == value else None
        except ValueError:
            return None
    if spec == 'pr':
        match = re.fullmatch(r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/([0-9]{1,10})', value)
        return int(match[1]) if match else None
    if isinstance(spec, frozenset):
        return value if value in spec else None
    if not spec.fullmatch(value):
        return None
    if spec is ID and ('://' in value or value.count('/') > 1):
        return None
    return value if history.redact(value, roots) == value else None


def project(value, spec, roots, counts):
    if isinstance(spec, dict) and isinstance(value, dict):
        result = {}
        for key, child in spec.items():
            if key.startswith('_note'):
                continue
            if isinstance(child, Digest):
                source = value.get(child.source)
                if type(source) is str:
                    source = source.encode('utf-8', errors='surrogatepass')
                    result[key] = hashlib.sha256(source).hexdigest()
                elif child.source in value:
                    counts['wrong type'] += 1
                elif key in value:
                    digest = project(value[key], DIGEST, roots, counts)
                    if digest is not None:
                        result[key] = digest
            elif key in value:
                clean = project(value[key], child, roots, counts)
                if clean is not None:
                    result[key] = clean
        return result
    if isinstance(spec, Index) and isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key.startswith('_note'):
                continue
            clean_key = project(key, spec.key, roots, counts)
            if clean_key is not None:
                clean = project(item, spec.value, roots, counts)
                if clean is not None:
                    result[clean_key] = clean
        return result
    if isinstance(spec, tuple) and isinstance(value, list):
        rows = (project(item, spec[0], roots, counts) for item in value)
        return [row for row in rows if row is not None]
    if not isinstance(spec, (dict, Index, tuple)):
        clean = try_scalar(value, spec, roots, counts)
        if clean is not None:
            return clean
    counts['wrong type'] += 1
    return None


def mark_last_verdict(value):
    for project_state in value.get('projects', {}).values():
        for stage in project_state.get('stages', {}).values():
            verdicts = [(row['at'], row['verdict']) for row in stage.get('attempts', ())
                        if 'at' in row and 'verdict' in row]
            if verdicts:
                stage['last_verdict_at'], stage['last_verdict'] = max(verdicts)


def gate_posted_index(value, days, counts):
    if not isinstance(value, dict) or not isinstance(value.get('posted'), dict):
        raise ValueError('invalid gate posted index')
    posted = {}
    for sha, row in value['posted'].items():
        if not isinstance(row, dict):
            counts['wrong type'] += 1
            continue
        at = timestamp(row.get('at'))
        if at is None:
            counts['wrong type'] += 1
            continue
        if at[:10] not in days:
            continue
        fields = {'at': at}
        if 'state' in row:
            fields['state'] = row['state']
        if 'key' in row:
            key = row['key']
            if type(key) is not str:
                counts['wrong type'] += 1
            else:
                keys, _, selection = key.partition(' selection:')
                suites = [token.split(':', 1)[0] for token in keys.split() if ':' in token]
                fields['suites'] = sorted(set(suites + (selection.split(',') if selection else [])))
        if 'description' in row:
            description = row['description']
            if type(description) is not str:
                counts['wrong type'] += 1
            else:
                label = re.search(r'(?:^|: )(PR [0-9]{1,10}):', history.text(description))
                if label:
                    fields['description'] = label[1] + ':'
        posted[sha] = fields
    return {'posted': posted}
