"""Read-only attempt health for the Factory."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
import json
import os
import math
import re
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[2] / "router"))
from ciq_journal import Journal


HOUR = 3600
HISTORY = 6 * HOUR
ADMISSION = re.compile(r"^admission identity job=(\S+)")
LAND_OUTCOMES = {
    "gate-budget": ("timeout", "gate budget exceeded", False),
    "gate-budget-retry": ("timeout", "gate budget exceeded", True),
    "gate-infra-retry": ("infra", "landing gate infrastructure failure", True),
    "host-wait": ("infra", "waiting for a host", False),
    "host-wait-retry": ("infra", "waiting for a host", True),
    "host-retry": ("infra", "landing gate infrastructure failure", True),
}
COPY_TIMEOUT = re.compile(r"^copy-in (?:slot wait|I/O timeout) job=(\S+) host=(\S+) released")
SLOW_RETRY = re.compile(r"^slow host retry job=(\S+) root_job=(\S+) host=(\S+) target=\S+ reason=(.*)")
REASONS = (
    (r"(?:seed_failed|shared_lower_failed)(?=.*\bssh\b.*timed?[-_ ]?out)", "infra", "copy seed failed: SSH timed out"),
    (r"\bssh connect(?:ion)? timed?[-_ ]?out", "infra", "SSH connect timed out"),
    (r"seed_failed|shared_lower_failed", "infra", "copy seed failed"),
    (r"gate[- ]budget|\bbudget exceeded\b", "timeout", "gate budget exceeded"),
    (r"host[- ]wait", "infra", "waiting for a host"),
    (r"work run cap|safety cap|run[- ]time cap|run cap|capped", "timeout", "run time cap reached"),
    (r"timed?[-_ ]?out|timeout|deadline|command over", "timeout", "attempt timed out"),
    (r"memory cap|cgroup|oom", "infra", "cgroup memory cap reached"),
    (r"sigkill|exit 137", "infra", "runner killed (SIGKILL)"),
    (r"lost runner or result|lost.host|remote exit missing|host.lost|runner.lost", "infra", "lost runner or result"),
    (r"reconnect|ssh|transport", "infra", "SSH connection interrupted"),
    (r"overload", "infra", "host overloaded"),
    (r"copy.in|unpack|workspace", "infra", "workspace setup failed"),
)
REASONS = tuple((re.compile(p, re.I | re.S), kind, label) for p, kind, label in REASONS)


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def timestamp(value):
    if isinstance(value, str):
        try:
            instant = datetime.fromisoformat(value)
            return instant.timestamp() if instant.tzinfo else None
        except ValueError:
            return None
    return number(value)


def classify(reason, default=None):
    for pattern, kind, label in REASONS:
        if pattern.search(str(reason or "")):
            return kind, label
    return default


def duration(row, *keys):
    for key in keys:
        if (value := number(row.get(key))) is not None:
            return value
    return None


class Tail:
    """Keep byte offsets; finish a partial append on the next read."""
    def __init__(self, path, limit, rotated=False):
        self.path, self.limit = path, limit
        self.previous = path.with_name(path.name + ".1") if rotated else None
        self.offsets = {}

    def poll(self):
        for path in (self.previous, self.path):
            if path is None:
                continue
            try:
                with path.open("rb") as stream:
                    yield from self._rows(stream)
            except OSError:
                continue

    def _rows(self, stream):
        """Stream the complete lines after the stored offset, at most `limit` bytes, one line in memory at a time."""
        stat = os.fstat(stream.fileno())
        key = (stat.st_dev, stat.st_ino)
        offset = self.offsets.get(key, 0)
        if offset > stat.st_size:
            offset = 0
        position = max(offset, stat.st_size - self.limit)
        stream.seek(position)
        partial = position > offset
        while position < stat.st_size:
            line = stream.readline(stat.st_size - position)
            if not line.endswith(b"\n"):
                return
            position += len(line)
            self.offsets[key] = position
            if partial:
                partial = False
                continue
            for part in line.splitlines():
                try:
                    row = json.loads(part)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row


@dataclass(frozen=True)
class Attempt:
    job: str
    at: float
    host: str | None
    kind: str
    reason: str
    retry: bool = False
    run: float | None = None


def setup_time(row):
    to_exec, queued = duration(row, "to_exec_s"), duration(row, "queued_s")
    if to_exec is not None and queued is not None:
        return max(0, to_exec - queued)
    return duration(row, "sync_s") or 0


def heavy(row):
    job = row.get("job")
    stamp = timestamp(row.get("ts"))
    at = heavy_time(row, stamp)
    ran = duration(row, "run_s", "capped_s")
    for key, phases in row.items():
        if ran is None and key.endswith("_phases") and isinstance(phases, dict):
            ran = duration(phases, "command_s")
    if ran is None and (wall := duration(row, "duration_s")) is not None:
        ran = max(0, wall - setup_time(row))
    if not job or at is None or row.get("dry"):
        return None
    retry = row.get("retrying") is True
    cls = row.get("attempt_class")
    long_job = row.get("long") or {}
    reason = row.get("attempt_reason") or row.get("warning") or row.get("proof_reason")
    issue = None
    if row.get("capped_s") or (isinstance(long_job, dict) and long_job.get("enforced")):
        issue = ("timeout", "run time cap reached")
        if isinstance(long_job, dict) and long_job.get("enforced"):
            ran = duration(long_job, "limit_s") or ran
    elif row.get("execution_timeout"):
        issue = ("timeout", "attempt timed out")
    elif row.get("memory_cap_gib"):
        issue = ("infra", "cgroup memory cap reached")
    elif retry or cls == "infra" or row.get("exit") not in (None, 0):
        issue = classify(reason)
        if not issue and (cls == "infra" or retry):
            issue = ("infra", "infrastructure failure")
    if not issue and row.get("exit") == 124:
        issue = ("timeout", "attempt timed out" if row.get("host") else "queue deadline exceeded")
    if issue:
        if row.get("command_started") is False or not row.get("host"):
            ran = 0
        return Attempt(job, at, row.get("host"), *issue, retry, ran)


def ciq_events(rows, copy_timeouts):
    starts, ends, issues = {}, defaultdict(list), []
    for row in sorted(rows, key=lambda r: timestamp(r.get("t")) or 0):
        job, at, ev = row.get("job"), timestamp(row.get("t")), row.get("ev")
        if not job or at is None:
            continue
        if ev == "start" or (ev == row.get("host") and row.get("host")):
            starts[job] = (at, row.get("host"))
            continue
        if ev not in ("end", "requeue", "left"):
            continue
        start, host = starts.pop(job, (None, None))
        host = row.get("host") or row.get("from") or host
        ran = duration(row, "run_s", "ran")
        if ev == "requeue" and ran is None and str(row.get("why") or "").startswith("back in the queue after "):
            ran = 0
        if ran is None and start is not None:
            ran = max(0, at - start)
        failure = row.get("failure_class") or row.get("failureClass")
        reason = row.get("reason") or row.get("why")
        code = str(failure or "").lower()
        if ev == "requeue":
            matches = copy_timeouts.get((job, host), [])
            copy_timeout = next((t for t in matches if (start is None or start <= t) and 0 <= at - t <= 120), None)
            if copy_timeout is not None:
                matches.remove(copy_timeout)
                issues.append(Attempt(job, at, host, "timeout", "copy-in timed out", True, 0))
            else:
                issue = classify(reason, ("infra", "returned to the queue"))
                issues.append(Attempt(job, at, host, *issue, True, ran))
        else:
            issue = classify(failure) or classify(reason)
            if not issue and code in ("infra", "infrastructure", "host", "runner", "lost"):
                issue = ("infra", "infrastructure failure")
            if ev == "end":
                ends[job].append((at, host, ran, issue))
            elif issue:
                issues.append(Attempt(job, at, None, *issue, False, 0))
    issues.extend(Attempt(job, at, host, "timeout", "copy-in timed out", True, 0)
                  for (job, host), times in copy_timeouts.items() for at in times)
    return ends, issues


def land_code(row):
    code = row.get("outcome")
    if code == "not-landed" and row.get("verdictClass") == "budget":
        return "gate-budget"
    return code if code in LAND_OUTCOMES else None


def land_events(outbox, ledger):
    gates = {}
    for row in ledger:
        code = land_code(row)
        if not code or row.get("dryRun"):
            continue
        at = timestamp(row.get("gateFinishedAt"))
        start = timestamp(row.get("gateStartedAt"))
        if at is None or row.get("pr") is None:
            continue
        job = f"pr:{row['pr']}"
        kind, reason, retry = LAND_OUTCOMES[code]
        ran = duration(row, "run_s")
        stages = row.get("stageSeconds") or {}
        if ran is None and start is not None and not code.startswith("host-wait"):
            ran = max(0, at - start - sum(duration(stages, key) or 0
                                         for key in ("bundle", "queue", "sync", "install", "gitSetup")))
        gates[(job, at, code)] = Attempt(job, at, row.get("host"), kind, reason, retry, ran)
    for row in outbox:
        if row.get("kind") != "cicd":
            continue
        code = row.get("alert") or row.get("key")
        if code not in ("gate-budget", "host-wait"):
            continue
        at = timestamp(row.get("at"))
        if at is None:
            continue
        job = f"pr:{row['pr']}" if row.get("pr") is not None else "land"
        match = next((a for (key, _, source_code), a in gates.items()
                      if abs(a.at - at) <= 10 and
                      ((source_code == code and key == job) or (code == "host-wait" and source_code == "host-retry"))), None)
        if match is None:
            kind, reason, retry = LAND_OUTCOMES[code]
            gates[(job, at, code)] = Attempt(job, at, row.get("host"), kind, reason, retry, duration(row, "run_s"))
    return list(gates.values())


def invocation_events(rows):
    for row in rows:
        at = timestamp(row.get("finished_at"))
        start = timestamp(row.get("started_at"))
        job = row.get("job")
        if not job or at is None:
            continue
        job = f"land-job:{job}"
        tried = row.get("attempts") or []
        if not isinstance(tried, list):
            continue
        elapsed = start
        for index, attempt in enumerate(tried):
            if not isinstance(attempt, dict):
                continue
            ran = duration(attempt, "run_s", "elapsed_seconds")
            # Legacy rows give ordered gate durations and the invocation start, without per-gate timestamps.
            end = timestamp(attempt.get("finished_at")) or (min(at, elapsed + ran)
                                                           if elapsed is not None and ran is not None else at)
            elapsed = end
            result = attempt.get("result")
            failure = str(attempt.get("failure_class") or result or "").lower()
            issue = classify(attempt.get("reason")) or classify(failure)
            if not issue and failure in ("infra", "infrastructure"):
                issue = ("infra", "landing gate infrastructure failure")
            if issue:
                yield Attempt(job, end, attempt.get("host"), *issue, index + 1 < len(tried), ran)
        if not tried and (row.get("outcome") == "infra" or row.get("error_kind") == "infra"):
            yield Attempt(job, at, row.get("host"), "infra", "landing gate infrastructure failure")


def queue_facts(rows):
    admissions, retries, copy_timeouts = {}, {}, defaultdict(list)
    for row in rows:
        message = row.get("msg")
        at = timestamp(row.get("ts"))
        if not isinstance(message, str) or at is None:
            continue
        if match := ADMISSION.match(message):
            if row.get("pid") is not None:
                admissions[match[1]] = (row["pid"], at)
        elif match := COPY_TIMEOUT.match(message):
            copy_timeouts[match.groups()].append(at)
        elif match := SLOW_RETRY.match(message):
            job, root, host, reason = match.groups()
            retries[job] = (root, Attempt(job, at, host, *classify(reason, ("infra", "infrastructure failure")), True))
    return admissions, retries, copy_timeouts


def badges(rows):
    kinds = {row.kind for row in rows}
    retry = sum(row.retry for row in rows)
    reasons = Counter(row.reason for row in rows)
    if not kinds:
        return None
    wording = ", ".join(f"{reason} ({count} times)" if count > 1 else reason
                        for reason, count in reasons.most_common(3))
    return {"retries": retry, "kind": "timeout" if "timeout" in kinds else "infra", "reason": wording}


@dataclass
class Health:
    attempts: list
    by_job: dict
    roots: dict
    failed: frozenset = frozenset()

    def job(self, job, since=None, until=None):
        root = self.roots.get(job, job)
        rows = self.by_job.get(root, [])
        if since is not None:
            rows = [a for a in rows if a.at >= since]
        if until is not None:
            rows = [a for a in rows if a.at <= until]
        return badges(rows)

    def recent(self, now):
        return [a for a in self.attempts if 0 <= now - a.at < HOUR]

    def failed_job(self, job):
        """True when a final heavy row of this job exited non-zero."""
        return job in self.failed


def collect(heavy_rows, queue_rows, ciq_rows, outbox_rows, ledger_rows, invocation_rows):
    admissions, slow, copy_timeouts = queue_facts(queue_rows)
    ends, attempts = ciq_events(ciq_rows, copy_timeouts)
    roots = {}
    previous_by_pid = {}
    heavy_jobs = set()
    retry_records = set()
    exits = set()
    for row in heavy_rows:
        job = row.get("job")
        if not job or row.get("dry"):
            continue
        root = row.get("root_job") or job
        roots[job] = root
        if row.get("exit") not in (None, 0) and row.get("retrying") is not True:
            exits.add(job)
        if (a := heavy(row)) is None:
            continue
        key = (job, row.get("attempt"), row.get("ts"), a.host, a.reason)
        if row.get("retrying") is False and key in retry_records:
            continue
        if a.retry:
            retry_records.add(key)
        heavy_jobs.add(job)
        candidates = ends.get(job, [])
        matching = [i for i, (_, host, _, _) in enumerate(candidates) if a.host and host == a.host]
        if matching:
            index = min(matching, key=lambda i: abs(candidates[i][0] - a.at))
            at, host, ran, issue = candidates.pop(index)
            if ran is not None:
                ran = max(0, ran - setup_time(row))
            kind, reason = (a.kind, a.reason)
            if issue and (issue[0] == "timeout" and kind != "timeout" or reason == "infrastructure failure"):
                kind, reason = issue
            a = replace(a, at=at, host=a.host or host, kind=kind, reason=reason, run=ran if a.run is None else a.run)
        elif job in slow:
            a = replace(a, at=slow[job][1].at)
        attempts.append(a)
        if a.retry and row.get("pid") is not None:
            previous_by_pid[(row["pid"], job)] = (root, a.at)
    for job, (root, a) in slow.items():
        roots.setdefault(job, root)
        if job not in heavy_jobs:
            attempts.append(a)
    for job, rows in ends.items():
        attempts.extend(Attempt(job, at, host, *issue, False, ran) for at, host, ran, issue in rows if issue)
    # Heavy re-exec keeps its PID and writes the new CIQ ID before the new attempt finishes.
    by_pid = defaultdict(list)
    for job, (pid, at) in admissions.items():
        by_pid[pid].append((at, job))
    for pid, jobs in by_pid.items():
        jobs.sort()
        for (_, previous), (admitted, job) in zip(jobs, jobs[1:]):
            if prior := previous_by_pid.get((pid, previous)):
                root, ended = prior
                if -10 <= admitted - ended <= 120:
                    roots.setdefault(job, root)
    attempts.extend(land_events(outbox_rows, ledger_rows))
    attempts.extend(invocation_events(invocation_rows))
    attempts = sorted(attempts, key=lambda a: (a.at, a.job), reverse=True)
    by_job = defaultdict(list)
    for a in attempts:
        by_job[roots.get(a.job, a.job)].append(a)
    return Health(attempts, by_job, roots, frozenset(exits))


def public_row(attempt):
    # Source IDs and exception text stay internal. The row needs only a short job label.
    job = attempt.job
    if re.fullmatch(r"pr:[0-9]+", job):
        name = "#" + job.split(":")[1]
    elif re.fullmatch(r"land-job:[a-zA-Z0-9_-]{1,32}", job):
        name = "Job " + job.split(":")[1]
    elif re.fullmatch(r"[0-9]{14}-[a-f0-9]{4}", job):
        name = "Job " + job[-4:]
    else:
        name = "Landing attempt" if job.startswith("land") else "Job"
    return {"label": name, "at": attempt.at, "run_s": attempt.run, "health": badges([attempt])}


def summarize(health, now, host_id):
    hosts, landing, wasted = defaultdict(lambda: {"count": 0, "recent": []}), [], 0
    for a in health.recent(now):
        counts = a.retry or a.kind == "timeout"
        if counts and a.run is not None:
            wasted += min(a.run, a.at - (now - HOUR))
        if a.host:
            h = hosts[host_id(a.host)]
            h["count"] += int(counts)
            if len(h["recent"]) < 12:
                h["recent"].append(public_row(a))
        if a.job.startswith(("pr:", "land")) and len(landing) < 20:
            landing.append(public_row(a))
    return hosts, {"wasted_job_minutes": round(wasted / 60, 1), "landing": landing}


def heavy_time(row, stamp):
    # The initial timestamp precedes placement. Newer records include a finish time.
    if (end := timestamp(row.get("finished_at"))) is not None:
        return end
    if stamp is not None:
        return stamp + (duration(row, "duration_s") or 0) + (duration(row, "queued_s") or 0)


def ciq_attempt(row):
    return row.get("ev") in ("end", "left", "requeue", "start", row.get("host"))


def source_time(key, row):
    if key == "heavy":
        if not row.get("job") or row.get("dry"):
            return None
        if not (row.get("retrying") or row.get("execution_timeout") or row.get("exit") not in (None, 0)
                or row.get("root_job") and row["root_job"] != row["job"]):
            return None
        return heavy_time(row, timestamp(row.get("ts")))
    if key == "queue" and not str(row.get("msg", "")).startswith(("admission identity", "slow host retry", "copy-in slot wait", "copy-in I/O timeout")):
        return None
    if key == "ledger" and not land_code(row):
        return None
    return timestamp(row.get("finished_at") or row.get("gateFinishedAt") or row.get("at") or row.get("t") or row.get("ts"))


class Reader:
    def __init__(self, paths, limit):
        self.tails = {key: Tail(path, limit, rotated=key in ("heavy", "queue"))
                      for key, path in paths.items() if key != "ciq" and path is not None}
        self.ciq = Journal(paths["ciq"], accept=ciq_attempt) if paths["ciq"] is not None else None
        self.rows = {key: [] for key in paths}

    def poll(self, now):
        for key, tail in self.tails.items():
            rows = self.rows[key]
            rows.extend((at, row) for row in tail.poll()
                        if (at := source_time(key, row)) is not None and now - at <= HISTORY)
            self.rows[key] = [(at, row) for at, row in rows if now - at <= HISTORY]
        if self.ciq is not None:
            self.rows["ciq"] = self.ciq.update(now - HISTORY)
        source = {key: [row for _, row in rows] for key, rows in self.rows.items()}
        return collect(source["heavy"], source["queue"], source["ciq"], source["outbox"],
                       source["ledger"], source["invocations"])
