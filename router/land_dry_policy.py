"""Land-dry agent work: home first; Mac overflow yields to gates and aged batches."""


BUILDER_TASK_PREFIXES = ('author-preflight-', 'builder-preflight-', 'builder-check-')


def builder_matches(task):
    return str(task or '').startswith(BUILDER_TASK_PREFIXES)


def matches(job, cfg):
    rule = cfg.get('land_dry') or {}
    prefix = rule.get('task_prefix')
    return (rule.get('enabled') is True and bool(prefix) and str((job or {}).get('task') or '').startswith(prefix)
            or builder_matches((job or {}).get('task')))


def runner_gate_mode(job, cfg, gate=False):
    """Ready gates use the real gate's runner caps while retaining their work lane."""
    return bool(gate or matches(job, cfg))


def constraints(task, cfg, lane, platform, local=False):
    if builder_matches(task):
        return platform  # keep the builder's declared platform; native checks can request Darwin
    if not matches({'task': task}, cfg):
        return platform
    if lane not in ('', 'work') or platform not in (None, 'linux', 'darwin') or local:
        raise ValueError('land-dry jobs require the work lane and routed hosts')
    return platform


def outside_blocked(task, cfg):
    """Rule R028 permits the home host and Mac overflow, never an outside runner."""
    return not builder_matches(task) and matches({'task': task}, cfg)


def execution_rule(job, cfg):
    if builder_matches((job or {}).get('task')):
        return None  # retain the builder's existing native timeout and work-lane execution rule
    if not matches(job, cfg):
        return None
    return {'max_run_s': float(cfg['land_dry']['max_run_s']), 'mode': 'enforce',
            'allow_long': False, 'lane': 'work'}
