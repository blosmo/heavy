"""Track paused running jobs and time excluded from owner-closed waits."""

from pathlib import Path
import re

import shape


def stopped_client(pid, proc=Path("/proc")):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        fields = (proc / str(pid) / "stat").read_text(errors="replace").rpartition(")")[2].split()
    except OSError:
        return False
    return bool(fields and fields[0] == "T")


def owner_pause_window(job, closed, at):
    why = job.get("why") or ""
    if why.startswith("turn on ") or any(part.endswith(" allowed") for part in why.split("; ")):
        return None
    windows = []
    for host, kind, text in shape.why_parts(why):
        if kind in ("os", "mac", "overflow") or text.startswith("required tool unavailable:") or "job wants --os" in text:
            continue
        close = closed.get(host) or {}
        until = close.get("until") or 0
        if until <= at or not re.match(r"owner\b", (close.get("reason") or "").strip(), re.I):
            return None
        windows.append((close.get("since") or at, until))
    if windows:
        return max(start for start, _ in windows), min(end for _, end in windows)
    return None


class Tracker:
    def __init__(self, client_stopped=stopped_client, *, wait_clocks=None):
        self.client_stopped = client_stopped
        self.intervals = {}
        self.wait_clocks = wait_clocks or {}

    def mark_queue(self, queue, reports, now, report_max_age, fallback_closed=None):
        self.mark(queue["running"], reports, now, report_max_age)
        at = queue.get("at") or now
        closed = shape.closed_rows(queue.get("closed"), fallback_closed)
        clocks = {}
        for job in queue.get("waiting") or []:
            key = job.get("job")
            if not key:
                continue
            before = self.wait_clocks.get(key) or {}
            excluded = before.get("excluded_s", 0)
            pause = before.get("pause")
            window = owner_pause_window(job, closed, at)
            if pause and (not window or window[0] >= pause[1]):
                excluded += max(0, min(at, pause[1]) - pause[0])
                pause = None
            waited = job.get("waited") or 0
            if window:
                since = pause[0] if pause else max(at - waited, window[0], before.get("open_at", 0))
                clocks[key] = {"excluded_s": excluded, "pause": [since, window[1]]}
                job.update(wait_paused=True, active_wait_s=max(0, waited - excluded - max(0, at - since)))
            elif excluded:
                clocks[key] = {"excluded_s": excluded, "open_at": before.get("open_at", at)}
                job.update(wait_paused=False, active_wait_s=max(0, waited - excluded))
        self.wait_clocks = clocks

    def snapshot(self):
        running = [[key, pid, total, since] for (key, pid), (total, since) in self.intervals.items()]
        return running, self.wait_clocks

    def mark(self, jobs, reports, now, report_max_age):
        # A job and its client PID identify one attempt across queue samples.
        intervals = {}
        for job in jobs:
            key = job.get("job"), job.get("pid")
            if not key[0]:
                continue
            host = job.get("host")
            at, rows = reports.get(host, (None, {}))
            stopped_remote = (isinstance(at, (int, float)) and 0 <= now - at <= report_max_age
                              and rows.get(key[0], {}).get("stopped") is True)
            paused = self.client_stopped(key[1]) or stopped_remote
            total, since = self.intervals.get(key, (0, None))
            if paused and since is None:
                since = now
            if not paused and since is not None:
                total += max(0, now - since)
                since = None
            if since is not None or total:
                intervals[key] = total, since
                job["paused"] = paused
                job["paused_s"] = int(total + (max(0, now - since) if since is not None else 0))
        self.intervals = intervals
