#!/usr/bin/python3
"""Report sustained mini SSH failures, drive and Docker incidents and stalled watchers as alerts to
mini_alerts.topic, sent through the site's notify adapter (router/notify.py; mini_alerts.notify chooses another)."""

import argparse
import datetime
import fcntl
import json
import os
from pathlib import Path
import subprocess
import time
import sys

import heavy
import notify
import site_config

WATCHED_MINIS = tuple(site_config.get("hosts.watched_minis"))   # mini_alerts.hosts default
DOCKER_WATCHDOG_HOST = site_config.get("hosts.docker_watchdog")  # the mini whose Docker watchdog status this reads


def observe(previous, reachable, now, down_after=600, max_gap=180):
    state = dict(previous)
    last = state.get('last_probe')
    if last is not None and (now < last or now - last > max_gap):
        state.pop('failed_since', None)
    state['last_probe'] = now
    if reachable:
        state.pop('failed_since', None)
        if state.get('down', False):
            state['down'] = False
            return state, 'UP'
    else:
        if 'failed_since' not in state:
            state['failed_since'] = now
            if not state.get('down', False):
                state['episode'] = now
        if not state.get('down', False) and now - state['failed_since'] >= down_after:
            state['down'] = True
            return state, 'DOWN'
    return state, None


def probe(name, cfg):
    return heavy.probe_health_reason(heavy.cached_probe(name, cfg, fresh=True)) is None


def post(name, event, state, cfg, repeat_at=None):
    settings = cfg['mini_alerts']
    began = datetime.datetime.fromtimestamp(state['episode'], datetime.timezone.utc).isoformat()
    text = ('compute-router mini %s %s. ' % (name, event) +
            ('Every router health probe failed for at least %ds. ' % max(600, settings.get('down_after_s', 600)) if event == 'DOWN'
             else 'The router health probe passes again. ') + 'Outage began at %s.' % began)
    if repeat_at is not None:
        text += ' Still down at %s.' % datetime.datetime.fromtimestamp(repeat_at, datetime.timezone.utc).isoformat()
    return post_text(text, cfg)


def post_text(text, cfg):
    queue = cfg.get('_mini_alert_queue')
    if queue is not None:
        if text not in queue:
            queue.append(text)
        return True
    return deliver_text(text, cfg)


def notify_settings(cfg):
    """The settings of the notify adapter (router/notify.py): mini_alerts, with mini_alerts.notify over them."""
    settings = dict(cfg['mini_alerts'])
    settings.update(settings.pop('notify', None) or {})
    return settings


def deliver_text(text, cfg, *, channel='event'):
    """Send one alert to mini_alerts.topic through the site's notify adapter. True only on a confirmed delivery."""
    settings = notify_settings(cfg)
    return notify.send(channel, text, settings['topic'], settings).delivered


# ---- external-drive health (rule R004): external CI volumes on the minis ----
DISK_PROBE = (
    "import os, sys, time\n"
    "root = sys.argv[1]\n"
    "t0 = time.time()\n"
    "if not os.path.ismount(root): print('unmounted'); sys.exit(0)\n"
    "names = None\n"
    "for attempt in range(5):\n"
    "    try: names = os.listdir(root); st = os.statvfs(root); break\n"
    "    except InterruptedError: time.sleep(0.5)\n"
    "if names is None: print('slow listdir kept returning EINTR'); sys.exit(0)\n"
    "for name in ('.civol-id', 'README-CIVOL.txt'):\n"
    "    path = os.path.join(root, name)\n"
    "    if os.path.isfile(path):\n"
    "        fd = os.open(path, os.O_RDONLY)\n"
    "        try: os.read(fd, 4096)\n"
    "        finally: os.close(fd)\n"
    "        break\n"
    "print('ok %.1f %d' % (time.time() - t0, st.f_bavail * st.f_frsize // (1 << 30)))\n")


def disk_volumes(cfg):
    """{host: [volume roots]}: mini_alerts.disk_volumes, else each machine's civol.root."""
    settings = cfg.get('mini_alerts') or {}
    out = {}
    for name in settings.get('hosts', list(WATCHED_MINIS)):
        machine = cfg['machines'].get(name) or {}
        vols = (settings.get('disk_volumes') or {}).get(name)
        if vols is None:
            vols = [v for v in [((machine.get('civol') or {}).get('root'))] if v]
        if vols and not heavy.host_excluded(name, cfg):
            out[name] = list(vols)
    return out


def disk_read(name, volume, cfg, hang_s):
    """-> ('ok', detail) | ('slow', detail) | ('hang', detail) | ('unmounted', '') | ('unreachable', detail).
    A read that takes longer than hang_s counts as a hang (the ssh command is killed)."""
    machine = cfg['machines'][name]
    command = ['/usr/bin/ssh', '-F', heavy.SSH_CONFIG, '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=6',
               '-o', 'ConnectionAttempts=1', '-o', 'ControlMaster=no', '-o', 'ControlPath=none',
               '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=2']
    command += machine.get('ssh_opts', []) + [machine.get('ssh_host', name),
                                              '/usr/bin/python3 -c %s %s' % (heavy.shlex.quote(DISK_PROBE), heavy.shlex.quote(volume))]
    t0 = time.time()
    try:
        r = subprocess.run(command, capture_output=True, text=True, timeout=hang_s)
    except subprocess.TimeoutExpired:
        return 'hang', 'read of %s did not answer within %ds' % (volume, hang_s)
    except (OSError, subprocess.SubprocessError) as error:
        return 'unreachable', str(error)[:120]
    out = (r.stdout or '').strip()
    if r.returncode == 255:
        return 'unreachable', 'ssh exit 255'
    if out == 'unmounted':
        return 'unmounted', ''
    if out.startswith('slow '):
        return 'slow', out[5:]
    if out.startswith('ok'):
        parts = out.split()
        took = float(parts[1]) if len(parts) > 1 else 0.0
        slow_after = float((cfg.get('mini_alerts') or {}).get('disk_slow_s', 10))
        detail = 'read %.1fs, %s GB free' % (took, parts[2] if len(parts) > 2 else '?')
        return ('slow' if took >= slow_after else 'ok'), detail
    last = [line for line in (r.stderr or out).splitlines() if line.strip()]
    return 'slow', ('probe exit %d: %s' % (r.returncode, (last[-1] if last else '')[:120]))


def probe_slow(name, cfg):
    """The runner probe's disk_slow verdict heavy already holds for this host (no new probe)."""
    try:
        p = heavy.cached_probe(name, cfg)
    except Exception:
        p = None
    slow = (p or {}).get('disk_slow') or {}
    return ', '.join('%s %s' % (k, v) for k, v in sorted(slow.items())) if slow else None


def clock(ts):
    """HH:MM and the zone name for an alert: the zone of site setting alerts.time_zone (an IANA name), when the site
    file has one, else the host's local time zone."""
    name = site_config.get('alerts.time_zone', None)
    if name:
        import zoneinfo
        return datetime.datetime.fromtimestamp(ts, zoneinfo.ZoneInfo(name)).strftime('%H:%M %Z')
    return datetime.datetime.fromtimestamp(ts).astimezone().strftime('%H:%M %Z')


def disk_tick(cfg, states, now, dry=False):
    """One alert per incident (slow, hang or unmounted) per volume, then one recovery note. State lives under
    states['disks'][host][volume] = {since, kind, detail, alerted}. -> [(host, volume, event)]"""
    settings = cfg.get('mini_alerts') or {}
    if not settings.get('disk_alerts', True):
        return []
    hang_s = float(settings.get('disk_hang_s', 120))
    disks = states.setdefault('disks', {})
    for name in list(disks):
        if name not in cfg['machines'] or heavy.host_excluded(name, cfg):
            disks.pop(name, None)
    targets = [(h, v) for h, vols in disk_volumes(cfg).items() for v in vols]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        results = list(pool.map(lambda hv: disk_read(hv[0], hv[1], cfg, hang_s), targets))
    events = []
    for (name, volume), (kind, detail) in zip(targets, results):
        slow_note = probe_slow(name, cfg)
        if kind == 'ok' and slow_note:
            kind, detail = 'slow', 'runner probe: ' + slow_note
        if kind == 'unreachable':                     # SSH itself is down: the mini DOWN alert covers it
            continue
        st = disks.setdefault(name, {}).get(volume, {})
        if not st.get('alerted') and st.get('last_probe') is not None and now - st['last_probe'] > max(180, hang_s + 60):
            st = {}
        if kind == 'ok':
            if st.get('since') and (st.get('alerted') or now - st['since'] >= 600):
                text = ('compute-router disk recovered: %s %s answers again (%s since %s, %d min). %s.' %
                        (name, volume, st.get('kind', 'slow').upper(), clock(st['since']), int((now - st['since']) // 60), detail))
                if dry or post_text(text, cfg):
                    events.append((name, volume, 'RECOVERED'))
                    disks[name][volume] = {'last_ok': now}
                else:
                    heavy.warn('disk recovery note for %s %s not delivered; will retry' % (name, volume))
            else:
                disks[name][volume] = {'last_ok': now}
            continue
        if not st.get('since'):
            st = {'since': now, 'kind': kind, 'detail': detail, 'alerted': False}
        st['last_probe'] = now
        st['kind_now'], st['detail_now'] = kind, detail
        if st.get('alerted') and 'last_notified_at' not in st:
            st['last_notified_at'] = now
        repeat = st.get('alerted') and now - st['last_notified_at'] >= 21600
        changed = st.get('alerted') and st.get('kind') != kind
        if (not st.get('alerted') and now - st['since'] >= 600) or repeat or changed:
            label = {'slow': 'DISK SLOW', 'hang': 'DISK HANG', 'unmounted': 'DISK MISSING'}[kind]
            text = ('compute-router disk alert: %s %s %s since %s. %s. heavy stops admitting jobs that need it; '
                    'a recovery note follows.' % (name, volume, label, clock(st['since']), detail or 'volume not mounted'))
            if repeat:
                text += ' Still affected at %s.' % datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat()
            if dry or post_text(text, cfg):
                st['alerted'] = True
                st['kind'] = kind
                st['last_notified_at'] = now
                events.append((name, volume, label))
            else:
                heavy.warn('disk alert for %s %s not delivered; will retry' % (name, volume))
        disks[name][volume] = st
    return events


def docker_watchdog_tick(cfg, states, now, dry=False):
    name = DOCKER_WATCHDOG_HOST
    if name not in cfg.get('machines', {}) or heavy.host_excluded(name, cfg):
        return []
    # Two callers can run this watch; the host's Docker watchdog is read by the caller that watches it
    # (mini_alerts.hosts of that caller), so one incident gives one alert.
    if name not in ((cfg.get('mini_alerts') or {}).get('hosts') or list(WATCHED_MINIS) + [name]):
        return []
    machine = cfg['machines'][name]
    command = ['/usr/bin/ssh', '-F', heavy.SSH_CONFIG, '-o', 'BatchMode=yes',
               '-o', 'ConnectTimeout=4', '-o', 'ControlMaster=no', '-o', 'ControlPath=none']
    command += machine.get('ssh_opts', []) + [machine.get('ssh_host', name),
        '/bin/cat Library/Caches/compute-router/docker-watchdog-status.json']
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=12, check=True)
        status = json.loads(result.stdout)
        age = now - float(status['time'])
        if age < 0 or age > 180 or status['kind'] not in ('ok', 'socket-forward-failed', 'docker-unavailable'):
            return []
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return []
    state = states.setdefault('docker_watchdog', {})
    kind = status['kind']
    if kind == 'ok':
        if not state.get('alerted'):
            return []
        text = 'compute-router Docker recovered: %s host socket answers again. Incident began %s.' % (name, state['since'])
        event = 'RECOVERED'
    else:
        if state.get('alerted') == kind:
            if 'last_notified_at' not in state:
                state['last_notified_at'] = now
                return []
            if now - state['last_notified_at'] < 21600:
                return []
        state.setdefault('since', datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat())
        text = ('compute-router Docker alert: %s %s; the host probe failed twice. '
                'Colima was not restarted. Drain and inspect the host. Incident began %s.' % (name, kind, state['since']))
        if state.get('alerted') == kind:
            text += ' Still affected at %s.' % datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat()
        event = kind
    if dry or post_text(text, cfg):
        if kind == 'ok':
            state.clear()
        else:
            state['alerted'] = kind
            state['last_notified_at'] = now
        return [(name, 'docker', event)]
    heavy.warn('Docker watchdog alert delivery failed for %s; will retry' % name)
    return []


def watcher_heartbeat_tick(cfg, states, now, dry=False, persist=lambda: None):
    settings = cfg['mini_alerts'].get('watcher_heartbeats')
    if not settings:
        return []
    readings = states.setdefault('_watcher_heartbeats', {})
    stale = []
    limit = settings['max_age_s']
    for name, file in settings['files'].items():
        state = readings.setdefault(name, {})
        try:
            sampled = Path(file).stat().st_mtime
        except OSError:
            sampled = state.setdefault('missing_since', now)
        else:
            state.pop('missing_since', None)
            if 0 <= now - sampled <= limit:
                state.pop('sent', None)
        if now - sampled > limit and not state.get('sent'):
            stale.append(name)
    if not stale:
        return []
    text = f"CI watcher stalled. No completed sample within {limit // 60} min from " + ', '.join(stale) + '.'
    if not dry:
        # Preserve the missing-file clock and the prior delivery state if the notifier is unavailable.
        persist()
        if not deliver_text(text, cfg, channel='direct'):
            return []
        for name in stale:
            readings[name]['sent'] = True
        persist()
    return [(name, 'SAMPLE_STALE') for name in stale]


def tick(cfg, state_path=None, now=None, dry=False):
    settings = cfg.get('mini_alerts') or {}
    if not settings.get('enabled', False):
        return []
    path = Path(state_path or os.path.join(heavy.DATA, 'mini-health.json'))
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + '.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        try:
            states = json.loads(path.read_text())
        except FileNotFoundError:
            states = {}
        cfg = dict(cfg)
        cfg['_mini_alert_queue'] = states.setdefault('_pending_alerts', [])
        events = watcher_heartbeat_tick(cfg, states, time.time() if now is None else now, dry,
                                        lambda: heavy.write_json_atomic(str(path), states))
        for name in settings.get('hosts', list(WATCHED_MINIS)):
            if name not in cfg['machines'] or heavy.host_excluded(name, cfg):
                states.pop(name, None)
                continue
            old = states.get(name, {})
            state, event = observe(old, probe(name, cfg), time.time() if now is None else now,
                                   max(600, settings.get('down_after_s', 600)), settings.get('max_probe_gap_s', 180))
            if event:
                if dry:
                    events.append((name, event))
                elif post(name, event, state, cfg):
                    events.append((name, event))
                else:
                    state['down'] = old.get('down', False)
                    heavy.warn('mini health event delivery failed for %s %s; will retry' % (name, event))
            current = time.time() if now is None else now
            if state.get('down'):
                if event == 'DOWN':
                    state['last_notified_at'] = current
                elif 'last_notified_at' not in state:
                    state['last_notified_at'] = current
                elif current - state['last_notified_at'] >= 21600 and (dry or post(name, 'DOWN', state, cfg, repeat_at=current)):
                    state['last_notified_at'] = current
                    events.append((name, 'DOWN_REPEAT'))
            else:
                state.pop('last_notified_at', None)
            states[name] = state
        try:
            events.extend(docker_watchdog_tick(cfg, states, time.time() if now is None else now, dry))
        except Exception as error:
            heavy.warn('Docker watchdog alert check failed: %s' % str(error)[:200])
        try:
            events.extend(disk_tick(cfg, states, time.time() if now is None else now, dry))
        except Exception as error:
            heavy.warn('disk watch failed: %s' % str(error)[:200])
        if not dry:
            current = time.time() if now is None else now
            pending = states['_pending_alerts']
            if pending and current - states.get('_last_alert', 0) >= 1800:
                if deliver_text('\n\n'.join(pending), cfg):
                    states['_pending_alerts'] = []
                    states['_last_alert'] = current
            heavy.write_json_atomic(str(path), states)
        return events


def start_probe_recovery(cfg):
    settings = cfg.get('gate_probe_recovery') or {}
    if not settings.get('enabled') or heavy.caller_name(cfg) != settings.get('caller'):
        return
    folder = Path(heavy.DATA) / 'gate-probes'
    folder.mkdir(parents=True, exist_ok=True)
    unit = 'compute-router-gate-probe-recovery'
    # start_new_session does not escape the watcher's systemd cgroup. Use a
    # separate bounded unit so finishing the oneshot cannot kill recovery.
    active = subprocess.run(['systemctl', '--user', 'is-active', '--quiet', unit],
                            capture_output=True, timeout=10)
    if active.returncode == 0:
        return
    command = ['systemd-run', '--user', '--collect', '--quiet', '--unit=' + unit,
               '--property=Nice=10', '--property=CPUQuota=10%', '--property=MemoryMax=256M',
               '--property=RuntimeMaxSec=1800', sys.executable,
               str(folder / 'nightly-gate-probes.py'), '--recover']
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    if result.returncode:
        heavy.warn('gate probe recovery unit was not started: ' + result.stderr.strip()[:200])



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    cfg = heavy.load_cfg()
    if not args.dry_run:
        start_probe_recovery(cfg)
    events = tick(cfg, dry=args.dry_run)
    print(json.dumps({'events': events, 'dry_run': args.dry_run}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
