"""Apply the lane limit to observed command time and report slow host setup."""
from contextlib import suppress
import datetime
import json
import math
import os
import sys
import subprocess
import time

from remote.command_timing import command_timing_sample, JOB_TIMING_FIELDS

LONG_JOB_EXIT = 80
SETUP_NAMES = {
    "copy_in_s": "copy-in",
    "dependency_setup_s": "dependency preparation",
    "service_start_s": "service start",
    "runner_setup_s": "runner preparation",
}


def long_job_message(rule, enforced):
    minutes = rule["max_run_s"] / 60.0
    head = ("ended at %g min" % minutes) if enforced else ("has run %g min" % minutes)
    suffix = "; exit %d" % LONG_JOB_EXIT if enforced else ""
    lane, limit = rule["lane"], rule["max_run_s"]
    return (f"[heavy] this {lane}-lane command {head} (lanes.{lane}.max_run_s {limit:g}). "
            "Preserve the release gate and its evidence; ask the CI maintainers to review the measured limit "
            f"before another run{suffix}.\n")


def stderr(line):
    try:
        sys.stderr.write(line)
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


class Watch:
    def __init__(self, rule, rec, job_id, host, log_path, now_iso, queue_event, cancel=None):
        self.rule, self.rec, self.job_id, self.host = rule, rec, job_id, host
        self.log_path, self.now_iso, self.queue_event, self.cancel = log_path, now_iso, queue_event, cancel
        self.reason = ((os.environ.get("COMPUTE_LONG") or "").strip() or None
                       if rule and rule.get("allow_long", True) else None)
        self.fired = self.enforced = self.setup_warned = self.reconnecting = self.sampled = False
        self.command_s = self.remote_command_s = self.reconnect_command_s = 0.0
        self.controller_phases = {}
        self.remote_phases = {}
        self.event = None
        self.event_at = None

    def pause(self):
        self.reconnecting = True

    def observe(self, sample, check_command=True):
        if not isinstance(sample, dict):
            return
        self.sampled = True
        seconds = sample.get("command_s")
        if type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= self.remote_command_s:
            delta = seconds - self.remote_command_s
            if self.reconnecting:
                self.reconnect_command_s += delta
            else:
                self.command_s += delta
            self.remote_command_s = seconds
        self.reconnecting = False
        phases = sample.get("setup_phases")
        if isinstance(phases, dict):
            self.remote_phases = {key: value for key, value in phases.items()
                                  if key in SETUP_NAMES and type(value) in (int, float)
                                  and math.isfinite(value) and value >= 0}
        self.update_record()
        if not self.rule:
            return
        self.check_setup()
        if check_command and not self.fired and self.command_s >= self.rule["max_run_s"]:
            self.fire(sample.get("running", False))

    def update_record(self):
        setup = dict(self.controller_phases)
        for name, value in self.remote_phases.items():
            setup[name] = setup.get(name, 0) + value
        self.rec.update(command_s=round(self.command_s, 3), setup_s=round(sum(setup.values()), 3),
                        setup_phases={name: round(value, 3) for name, value in setup.items()},
                        reconnect_command_s=round(self.reconnect_command_s, 3))

    def check_setup(self):
        if self.setup_warned or self.rec["setup_s"] <= self.rule["max_run_s"]:
            return
        phases = self.rec["setup_phases"]
        phase = max(phases, key=phases.get)
        label, seconds = SETUP_NAMES[phase], phases[phase]
        if seconds <= self.rule["max_run_s"]:
            label, seconds = "host setup (main phase %s)" % label, self.rec["setup_s"]
        stderr(f"[heavy] {label} took {seconds:g} s on {self.host}; this is the host, not your command\n")
        self.setup_warned = True

    def record(self, event, at):
        row = {key: self.rec.get(key) for key in ("project", "repo", "task", *JOB_TIMING_FIELDS)}
        row.update(ts=at, job=self.job_id, host=self.host, ev=event, lane=self.rule["lane"],
                   limit_s=self.rule["max_run_s"], mode=self.rule["mode"], run_s=round(self.command_s, 1),
                   reason=self.reason if self.fired else None, cmd=str(self.rec.get("cmd") or "")[:200])
        try:
            with open(self.log_path, "a") as stream:
                stream.write(json.dumps(row) + "\n")
        except (OSError, TypeError, ValueError):
            pass

    def fire(self, running):
        self.fired = True
        self.enforced = not self.reason and self.rule["mode"] == "enforce"
        self.event = "long_allowed" if self.reason else "long_enforced" if self.enforced else "long"
        self.event_at = self.now_iso()
        self.record(self.event, self.event_at)
        if self.reason:
            return
        stderr(long_job_message(self.rule, self.enforced))
        try:
            self.queue_event("long", {"job": self.job_id, "host": self.host, "lane": self.rule["lane"],
                                      "limit_s": self.rule["max_run_s"], "mode": self.rule["mode"],
                                      "project": str(self.rec.get("project") or "")[-60:]})
        except Exception:
            pass
        if self.enforced and running and self.cancel:
            try:
                self.cancel(self.job_id)
            except Exception:
                pass

    def stop(self, rc):
        if self.rule or self.sampled:
            self.update_record()
        if self.rule:
            self.check_setup()
            self.rec["long"] = dict(limit_s=self.rule["max_run_s"], mode=self.rule["mode"], fired=self.fired,
                                    enforced=self.enforced, reason=self.reason)
            if self.event or self.setup_warned:
                self.record(self.event or "slow_setup", self.event_at or self.now_iso())
        return LONG_JOB_EXIT if self.enforced else rc


def wait_pro_copy(backend, proc, cap, state, path, warn):
    watch = getattr(backend, "long_watch", None)
    started = time.monotonic()
    try:
        while True:
            try:
                code = proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                if watch:
                    watch.observe(command_timing_sample(path))
                if cap and backend.capped_s is None and time.monotonic() - started > float(cap):
                    warn("safety cap: still running after %ds in the Pro copy; stopping it (pro.safety_cap_s)" % cap)
                    backend.capped_s = cap
                    with suppress(Exception):
                        proc.stdin.close()
            else:
                if watch:
                    watch.observe(command_timing_sample(path, finished=True), check_command=not state["sig"])
                return 128 + state["sig"] if state["sig"] else code
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def long_report(args, path):
    day = args[0] if args else datetime.date.today().isoformat()
    rows = {}
    try:
        with open(path) as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not str(row.get("ts") or "").startswith(day):
                    continue
                key = row.get("repo") or row.get("project") or "?"
                rows.setdefault(key, {})[row.get("job")] = row
    except OSError:
        pass
    out = [f"long jobs {day} (limit lanes.<lane>.max_run_s)"]
    for key in sorted(rows, key=lambda k: -len(rows[k])):
        items = list(rows[key].values())
        out.append("%s: %d job(s), %d with --long" % (key, len(items), sum(1 for row in items if row.get("reason"))))
        for row in items[:20]:
            command, setup = row.get("command_s"), row.get("setup_s")
            timing = f" [command {command:g} s, setup {setup:g} s]" if command is not None and setup is not None else ""
            host = f" on {row['host']}" if row.get("host") else ""
            reason = f" (reason: {row['reason']})" if row.get("reason") else ""
            out.append(f"  {row.get('job')} {row.get('ev')}{host} {row.get('task') or ''} "
                       f"{str(row.get('cmd') or '')[:100]}{timing}{reason}")
    print("\n".join(out))
    return 0
