"""Bounded CPU admission for an opt-in, worker-capped UNIT runner."""
from contextlib import contextmanager
import math

import site_config


def history_signature(cfg, signature, task, env):
    """Changing the cap-aware wrapper must not erase its full-speed resource history."""
    rule = cfg.get('unit_batch_admission') or {}
    family = rule.get('history_family')
    if (rule.get('enabled') is True and env.get('HEAVY_UNIT_BATCH_ADMISSION') == '1'
            and signature.get('class') == 'compute' and isinstance(family, str)
            and str(task).startswith(rule.get('task_prefix', site_config.get('projects.unit_batch_prefix')))):
        return dict(signature, family=family)
    return signature


def plan(cfg, job, name, probe, now):
    rule = cfg.get('unit_batch_admission') or {}
    peak = job.get('peak') or {}
    machine = cfg.get('machines', {}).get(name, {})
    if (rule.get('enabled') is not True or job.get('unit_batch_protocol') != '1'
            or job.get('unit_batch_lane') != 'batch' or job.get('job_class') != 'compute'
            or (job.get('repo_key') or peak.get('repo')) not in rule.get('repos', [])
            or not str(job.get('task', '')).startswith(rule.get('task_prefix', site_config.get('projects.unit_batch_prefix')))
            or machine.get('platform', 'darwin') != 'darwin' or name in (site_config.get('hosts.local_alias'), site_config.get('hosts.agent_home'))
            or not peak.get('enforced') or not probe):
        return None
    try:
        age = now - float(job['unit_batch_queued_at'])
        wait = float(rule['wait_s'])
        low, high = int(rule['min_workers']), int(job['unit_batch_max_workers'])
        overhead = float(rule['overhead_cpus'])
        cores = float(probe.get('ncpu') or machine['cores'])
        busy = float(probe['cpu_busy'])
        headroom = float(machine.get('headroom_pct', 0)) * cores / 100
        idle = cores - busy - headroom
        if (not all(math.isfinite(n) for n in (age, wait, overhead, cores, busy, idle))
                or wait <= 0 or age < wait or low < 4 or high < low or high > 8
                or overhead < 1 or cores <= 0 or not 0 <= busy <= cores):
            return None
        # Keep full-speed admission when the original ask already fits.
        if idle >= min(float(peak['cpus']), 0.8 * cores):
            return None
        workers = min(max(low, high - 1), math.floor(idle - overhead))
        cpus = workers + overhead
        if workers < low or cpus >= float(peak['cpus']):
            return None
        return dict(host=name, workers=workers, cpus=cpus, idle_cores=round(idle, 3),
                    waited_s=round(age, 3), wait_s=wait, normal_peak_cpus=peak['cpus'])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


@contextmanager
def provisional(job, selected):
    """Use the bounded ask through all normal guards, without changing other hosts."""
    if not selected:
        yield
        return
    saved = {key: job.get(key) for key in ('peak', 'reservation_cpus', 'startup_cpus', 'cpu_mean')}
    job['peak'] = dict(job['peak'], cpus=selected['cpus'], source='unit-workers')
    for key in ('reservation_cpus', 'startup_cpus', 'cpu_mean'):
        if job.get(key) is not None:
            job[key] = min(job[key], selected['cpus'])
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                job.pop(key, None)
            else:
                job[key] = value


def registration(info, selected):
    info = dict(info)
    if selected:
        info.update(peak_reservation_cpus=selected['cpus'], peak_reservation_source='unit-workers',
                    unit_batch_admission=selected)
        for key in ('cpus', 'reservation_cpus'):
            if info.get(key) is not None:
                info[key] = min(info[key], selected['cpus'])
    return info


def commit(job, selected):
    if selected:
        job['unit_batch_admission'] = selected
        job['peak'].update(cpus=selected['cpus'], source='unit-workers')
        for key in ('reservation_cpus', 'startup_cpus', 'cpu_mean'):
            if job.get(key) is not None:
                job[key] = min(job[key], selected['cpus'])
