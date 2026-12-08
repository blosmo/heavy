"""S6 bisect: find the landing that turned each red spec red.

Port of the App kit's bisect (scripts/ci/kit/bisect.mjs at feat/app 5a0a4aad), which is the more
general of the two old engines: a per-spec search over the first-parent landings from the green base to the
red tip, parallel probes and results reused from earlier runs (`cache`).

points: first-parent commits, oldest first; points[0] is the green base, points[-1] the red tip.
start: the window base index (the search starts with lo=start, hi=tip; lo is not known to pass yet).
A probe answers {spec: passed | failed | flaky | absent | missing} for one commit, or None (infrastructure).
`failed` means failed twice (the probe re-runs a failure once); `flaky` at a commit other than the tip
counts as passed. Final states: culprit, pre-existing (red at the green base), flaky, infrastructure.
Two-sided evidence (rules.json bisect.*): the culprit failed twice at its commit and passed at its parent;
the revert stage (S7) confirms both sides again before it acts.
"""
from concurrent.futures import ThreadPoolExecutor
import json

FINAL = ('culprit', 'pre-existing', 'infrastructure', 'flaky')


class BisectError(ValueError):
    pass


def initial_state(points, start, specs):
    if not isinstance(points, list) or len(points) < 2 or not isinstance(start, int) or not 0 <= start < len(points) - 1:
        raise BisectError('bisect needs a base before the tip')
    if not specs or not all(isinstance(s, str) and s for s in specs):
        raise BisectError('invalid red specs')
    return {'points': list(points), 'start': start, 'rounds': 0, 'probes': [],
            'specs': {s: {'status': 'searching', 'lo': start, 'hi': len(points) - 1, 'loKnown': False} for s in specs}}


def _observed(state, index, result, source):
    if result == 'flaky' and index != len(state['points']) - 1:
        return 'passed', source + ', passed on its rerun'
    return result, source


def apply(state, spec, index, raw, origin):
    item = state['specs'][spec]
    if item['status'] != 'searching':
        return
    result, source = _observed(state, index, raw, origin)
    if result == 'flaky':
        item.update(status='flaky', flakyAt=state['points'][index],
                    reason='flaky at %s (%s)' % (state['points'][index][:8], source))
        return
    if result == 'failed':
        if index == item['lo'] and not item['loKnown']:
            if item['lo'] > 0:
                item.update(hi=item['lo'], lo=0, loKnown=False)
            else:
                item.update(status='pre-existing', failedAt=state['points'][index])
        elif item['lo'] < index < item['hi']:
            item.update(hi=index, failSource=source)
        elif index == item['hi']:
            item.setdefault('failSource', source)
    elif result in ('passed', 'absent'):
        label = source + ', spec absent at this commit' if result == 'absent' else source
        if index == item['lo']:
            item.update(loKnown=True, passSource=label)
        elif item['lo'] < index < item['hi']:
            item.update(lo=index, loKnown=True, passSource=label)
    if item['status'] == 'searching' and item['loKnown'] and item['hi'] - item['lo'] == 1:
        item.update(status='culprit', culprit=state['points'][item['hi']], parent=state['points'][item['lo']])


def _kind(state, index, result):
    return _observed(state, index, result, '')[0]


def apply_cache(state, known):
    """known: {(sha, spec): result}. Flaky first, then failures, then passes from the newest down."""
    changed = True
    while changed:
        changed = False
        for spec, item in state['specs'].items():
            if item['status'] != 'searching':
                continue
            before = json.dumps(item, sort_keys=True)
            hits = [(i, known[(state['points'][i], spec)]) for i in range(item['lo'], item['hi'] + 1)
                    if (state['points'][i], spec) in known]
            for i, r in [h for h in hits if _kind(state, *h) == 'flaky']:
                apply(state, spec, i, r, 'cache')
            for i, r in [h for h in hits if _kind(state, *h) == 'failed']:
                apply(state, spec, i, r, 'cache')
            for i, r in sorted([h for h in hits if _kind(state, *h) in ('passed', 'absent')], key=lambda h: -h[0]):
                apply(state, spec, i, r, 'cache')
            if json.dumps(item, sort_keys=True) != before:
                changed = True


def plan_round(state, parallel):
    active = [(s, item) for s, item in state['specs'].items() if item['status'] == 'searching']
    chosen = []
    for _, item in active:
        if not item['loKnown'] and len(chosen) < parallel and item['lo'] not in chosen:
            chosen.append(item['lo'])
    groups = {}
    for _, item in active:
        if item['hi'] - item['lo'] - 1 > 0:
            groups['%d:%d' % (item['lo'], item['hi'])] = (item['lo'], item['hi'])
    for lo, hi in sorted(groups.values(), key=lambda g: (-(g[1] - g[0]), g[0])):
        free = parallel - len(set(chosen))
        if free <= 0:
            break
        count = min(free, hi - lo - 1)
        for k in range(1, count + 1):
            index = lo + _round_half_up(k * (hi - lo) / (count + 1))
            if index not in chosen:
                chosen.append(index)
    out = []
    for index in sorted(set(chosen)):
        specs = sorted(s for s, item in active
                       if (index == item['lo'] and not item['loKnown']) or item['lo'] < index < item['hi'])
        if specs:
            out.append({'index': index, 'sha': state['points'][index], 'specs': specs})
    return out


def _round_half_up(value):
    """JavaScript Math.round."""
    import math
    return int(math.floor(value + 0.5))


def run(state, probe, cache=(), parallel=1, max_rounds=50):
    """Drive the search. probe(sha, specs) -> {spec: result} or None. cache: [(sha, spec, result)]. The probes of
    one round run at the same time."""
    known = {}
    for sha, spec, result in cache:
        key = (sha, spec)
        known[key] = result if key not in known or known[key] == result else 'flaky'
    for _ in range(max_rounds):
        apply_cache(state, known)
        planned = plan_round(state, max(1, parallel))
        if not planned:
            break
        state['rounds'] += 1
        applied = []
        with ThreadPoolExecutor(max_workers=len(planned)) as pool:
            answers = list(pool.map(lambda item: probe(item['sha'], item['specs']), planned))
        for item, answer in zip(planned, answers):
            results = None if answer is None else {
                s: (answer.get(s) if answer.get(s) in ('passed', 'failed', 'flaky', 'absent') else 'missing') for s in item['specs']}
            pid = len(state['probes']) + 1
            state['probes'].append({'id': pid, 'round': state['rounds'], 'sha': item['sha'], 'index': item['index'],
                                    'specs': item['specs'], 'results': results})
            for s, r in (results or {}).items():
                if r not in ('missing', 'absent'):
                    known[(item['sha'], s)] = r
            applied.append((item, results, pid))
        for wanted in (('flaky',), ('failed',), ('passed', 'absent')):
            for item, results, pid in applied:
                for s, r in (results or {}).items():
                    if _kind(state, item['index'], r) in wanted:
                        apply(state, s, item['index'], r, 'probe %d' % pid)
        for item, results, pid in applied:
            for s in item['specs']:
                target = state['specs'][s]
                if target['status'] != 'searching':
                    continue
                if results is None:
                    target.update(status='infrastructure', reason='probe at %s ended without a result' % item['sha'][:8])
                elif results[s] == 'missing':
                    target.update(status='infrastructure', reason='probe at %s did not report the spec' % item['sha'][:8])
    else:
        raise BisectError('bisect did not finish in %d rounds' % max_rounds)
    open_specs = [s for s, item in state['specs'].items() if item['status'] not in FINAL]
    if open_specs:
        raise BisectError('bisect ended without a final state for ' + ', '.join(open_specs))
    return state


def culprits(state):
    groups = {}
    for spec, item in state['specs'].items():
        if item['status'] != 'culprit':
            continue
        group = groups.setdefault(item['culprit'], {'sha': item['culprit'], 'parent': item['parent'], 'specs': []})
        group['specs'].append(spec)
    return sorted(groups.values(), key=lambda g: state['points'].index(g['sha']))
