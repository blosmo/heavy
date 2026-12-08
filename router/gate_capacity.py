"""Advisory gate capacity. Normal admission still validates each actual job."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import math
import os
import time

import site_config


@contextmanager
def gate_context(router, repo, lane, command=None, peak=None, requirements=()):
    previous = dict(router._GATE_JOB)
    old_lane = os.environ.get('COMPUTE_LANE')
    router._GATE_JOB.clear()
    router._GATE_JOB.update(dry=True, admission_advisory=True, repo_key=repo, os='darwin', job_class='compute',
                           cmd=command or site_config.get('projects.caller_labels.thin_gate_units'), peak=peak or {}, planning_peak=peak or {}, preland=lane in ('gate', 'hotfix'),
                           hotfix=lane == 'hotfix', capabilities=list(requirements))
    os.environ['COMPUTE_LANE'] = lane
    try:
        yield
    finally:
        router._GATE_JOB.clear()
        router._GATE_JOB.update(previous)
        if old_lane is None:
            os.environ.pop('COMPUTE_LANE', None)
        else:
            os.environ['COMPUTE_LANE'] = old_lane


_UNSET = object()


def host_capacity(router, cfg, name, overhead, requirements, probe=_UNSET):
    """Report the same measured CPU, memory and disk eligibility as Heavy."""
    row = dict(eligible=False, max_workers=0)
    if router.host_excluded(name, cfg):
        return dict(row, reason='host excluded by policy')
    p = router.admission_probe(name, cfg, fresh=True) if probe is _UNSET else probe
    health = router.probe_health_reason(p)
    if health:
        return dict(row, reason=health)
    tools = p.get('tools') or ()
    if 'python3' not in tools or not any(t == 'node' or t.startswith('node@') for t in tools):
        return dict(row, reason='required tool unavailable')
    if router.capability_block(p, requirements) or any(
            (p.get('capabilities', {}).get(cap) or {}).get('ok') is not True for cap in requirements):
        return dict(row, reason='required capability unavailable')
    detail = {}
    room = router.measured_mini(name, p, cfg, reason=detail)
    if room is None:
        return dict(row, reason=detail.get('reason', 'CPU, memory or disk guard'))
    blocked = router.mini_start_slot_block(name, p, cfg)
    if blocked:
        return dict(row, reason=blocked)
    cores = p.get('ncpu') or (cfg.get('machines') or {}).get(name, {}).get('cores', 10)
    idle = room * cores
    workers = max(1, min(8, math.floor(cores - overhead)))
    return dict(row, eligible=True, cores=cores, idle_cores=round(idle,3), available_cores=round(idle,3),
                pending_cores=0, load_factor=1, max_workers=workers, running=len(router.admission_jobs(name, p)),
                reason='advisory; final admission required')


def planning_peak(router, cfg, repo, command, task, kind, declared=None, history=None):
    """Use the actual wrapper's fine/task/coarse history, as a real Heavy job does. declared: the job's
    HEAVY_RESERVE_CPUS (size buckets); history: a PeakHistory to reuse."""
    if not command:
        return {}
    settings = router.peak_admission.SETTINGS
    if history is None:
        rows = router.read_history([router.TIMING_LOG, router.LOG])
        history = router.peak_admission.PeakHistory(rows, settings)
    cores = min((m.get('cores', 10) for m in cfg['machines'].values()), default=10)
    estimates = []
    # Native carrier copies can have a repo identity; anonymous snapshot copies
    # use the same wrapper's coarse bucket. Cover both until copy-in chooses it.
    for history_repo in (repo, None):
        signature = router.peak_admission.signature(history_repo, 'compute', command, task, declared=declared)
        signature = router.unit_batch_admission.history_signature(cfg, signature, task, {})
        cpus, source, samples = router.peak_admission.reserve(
            history, signature, kind, command, settings, declared=declared,
            slot_cpus=router.job_cpus(command, cfg)[0], cores=cores)
        estimates.append(dict(cpus=cpus, source=source, samples=samples,
                              history_repo=history_repo))
    peak = max(estimates, key=lambda value:value['cpus'])
    return dict(peak, contexts=estimates,
                enforced=router.peak_admission.class_enforced(settings, 'compute'))


def snapshot(router, cfg, repo, lane='gate', overhead=1.5, requirements=(),
             command=None, task=None, kind='preland'):
    started = time.time()
    history = None
    settings = router.peak_admission.SETTINGS
    if command:
        history = router.peak_admission.PeakHistory(router.read_history([router.TIMING_LOG, router.LOG]), settings)
    peak = planning_peak(router, cfg, repo, command, task, kind, history=history)
    sized = {}
    def peak_for(ask):
        if not command:
            return None
        key = router.peak_admission.size_key(ask)
        if key not in sized:
            sized[key] = planning_peak(router, cfg, repo, command, task, kind, declared=ask, history=history)
        return sized[key]
    with gate_context(router, repo, lane, command, peak, requirements):
        router._GATE_JOB['planning_peak_for'] = peak_for
        names = [name for name in cfg['machines'] if name not in (site_config.get('hosts.local_alias'), site_config.get('hosts.agent_home'))
                 and router.host_platform(name, cfg) == 'darwin']
        def probe(name):
            if router.host_excluded(name, cfg):
                return None
            try:
                return router.admission_probe(name, cfg, fresh=True)
            except (OSError, ValueError):
                return None
        # Probe independent hosts together so the first sample does not go stale.
        with ThreadPoolExecutor(max_workers=4) as pool:
            probes = dict(zip(names, pool.map(probe, names)))
        hosts = {name: host_capacity(router, cfg, name, overhead, requirements, probes[name]) for name in names}
    eligible = [name for name, row in hosts.items() if row['eligible']]
    order = sorted(eligible, key=lambda name: (-hosts[name]['idle_cores'], hosts[name]['running'], name))
    return dict(schema=1, sampled_at=started, max_age_seconds=15, repo=repo, lane=lane,
                overhead_cpus=overhead, order=order, hosts=hosts, planning_peak=peak,
                advisory=True, final_admission_required=True)


def main(router, cfg, argv):
    parser = argparse.ArgumentParser(prog='heavy gate-capacity')
    parser.add_argument('--repo', required=True)
    parser.add_argument('--lane', choices=['gate', 'hotfix', 'release', 'batch'], default='gate')
    parser.add_argument('--requires', default='')
    parser.add_argument('--command', help='Actual wrapper source for reservation history; never executed')
    parser.add_argument('--task')
    parser.add_argument('--kind', default='preland')
    args = parser.parse_args(argv)
    print(json.dumps(snapshot(router, cfg, args.repo, args.lane,
                              requirements=tuple(filter(None, args.requires.split(','))),
                              command=args.command, task=args.task, kind=args.kind), sort_keys=True))
    return 0
