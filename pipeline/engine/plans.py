"""Dry plans of the gate and the batch (validation level 3, `ci plan`).

A plan is plain JSON. It has no effect: it lists the steps a stage would run for a tree and a set of
changed files, with their budgets and needs. The dry plan reserves the declared test budget of the gate
and names its selector (related-name or import-graph).
"""
from . import globs
from .rules import get as rule


def when_applies(when, changed):
    """Does a check run? changed=None means every file changed (the worst case)."""
    if when == 'always' or changed is None:
        return True
    match = globs.matcher(when['changed'])
    return any(match(path) or match(path + '/') for path in changed)


def docs_only(cfg, changed):
    patterns = cfg['repo'].get('docsOnly') or []
    if changed is None or not changed or not patterns:
        return False
    match = globs.matcher(patterns)
    return all(match(path) for path in changed)


def step(check, kind):
    out = {'id': check['id'], 'kind': kind, 'seconds': check['seconds'], 'needs': sorted(check.get('needs', []))}
    for key in ('use', 'run', 'baseline', 'mode', 'env'):
        if key in check:
            out[key] = check[key]
    out['inheritable'] = check.get('inheritable', 'baseline' in check and check['baseline']['kind'] == 'rerun-on-base')
    return out


def gate(cfg, changed=None):
    """The gate plan."""
    g = cfg['gate']
    docs = docs_only(cfg, changed)
    admission = [step(c, 'admission') for c in cfg.get('land', {}).get('admission', [])
                 if when_applies(c['when'], changed)]
    steps = [step(c, 'check') for c in g['checks'] if when_applies(c['when'], changed)]
    if 'tests' in g and not docs:
        t = g['tests']
        steps.append({'id': 'tests', 'kind': 'tests', 'use': t['use'], 'select': t['select']['kind'],
                      'maxFiles': t.get('maxFiles'), 'seconds': t['seconds'], 'needs': sorted(t.get('needs', []))})
    if 'smoke' in g and when_applies(g['smoke']['when'], changed):
        steps.append(step(g['smoke'], 'smoke'))
    seconds = sum(s['seconds'] for s in steps)
    admission_seconds = sum(s['seconds'] for s in admission)
    return {
        'stage': 'gate',
        'project': cfg['project'],
        'docsOnly': docs,
        'admission': admission,
        'steps': steps,
        'deferred': [d['id'] for d in g.get('defer', [])],
        'seconds': seconds,
        'budgetSeconds': g['budgetSeconds'],
        'admissionSeconds': admission_seconds,
        'limits': {'gate': rule('gate.maxBudgetSeconds'), 'landing': rule('gate.maxLandingSeconds')},
        'fits': seconds <= g['budgetSeconds']
                and admission_seconds + g['budgetSeconds'] <= rule('gate.maxLandingSeconds'),
    }


def batch(cfg):
    """The suites the merge batch runs."""
    return {
        'stage': 'batch',
        'project': cfg['project'],
        'inFlight': rule('batch.inFlight'),
        'atNewestTip': rule('batch.atNewestTip'),
        'suites': [{'id': s['id'], 'use': s.get('use'), 'timeoutSeconds': s['timeoutSeconds'],
                    'needs': sorted(s.get('needs', []))} for s in cfg['batch']['suites']],
    }
