"""The Time river's run history: which job ran on which host, from when to when, and how it ended.

The page draws one swimlane per host over the last WINDOW_S seconds. The queue only names the jobs that run now,
so this module keeps what it has seen across builds:

  running   a page job in state "running" (shape.jobs_from_status) or an in-place agent run (inplace.latest());
            its start is fixed the first time it is seen: the answer's time minus its ran_s.
  finished  a running run that a later answer no longer names; its end is the first build without it.

A finished queue job is "fail" when the attempt health names its job (attempts.Health.failed_job), "ok" once it
ended more than SETTLE_S ago and the attempt health is read and does not name it, else "ended". Agent runs stay
"ended": their record has no result. Finished runs older than WINDOW_S go, and at most CAP of them stay.
An unknown input (jobs or agent_runs None: no queue answer, no agent record) leaves its runs as they are.

history() reads finished runs of the last DAY_S back from the heavy job log and the agent run record, newest first,
one block at a time, so the page can scroll back and a restarted server starts with the last hour (Runs.warm).
"""
import json
import math
import os
import re
import urllib.parse

import shape

WINDOW_S = 3600
CAP = 400
SETTLE_S = 30
AGENT = "agent:"
DAY_S = 86400
HISTORY_CAP = 2000
BLOCK = 64 << 10
MAX_LINE = 1 << 20
SLACK_S = 900
AGENT_LOOKBACK_S = 7200
SPAN, SPAN_MIN, SPAN_MAX, AHEAD_S = 3600, 300, 14400, 60
NAMED_LANES = ("hotfix", "release", "gate", "batch", "revert")
JOB_FIELDS = ("job", "host", "cmd", "project", "repo", "task", "class", "kind", "caller_job", "shape", "factory_gate",
              "gate_head", "pr", "ref", "merge_batch", "named_lane", "hotfix", "preland", "exit", "finished_at",
              "duration_s")
_NUMBER = rb"\s*(-?[0-9]+(?:\.[0-9]*)?(?:[eE][-+]?[0-9]+)?)"
_FINISHED = re.compile(rb'"finished_at":' + _NUMBER)
_DURATION = re.compile(rb'"duration_s":' + _NUMBER)
_T = re.compile(rb'"t":' + _NUMBER)


class Runs:
    def __init__(self, window_s=WINDOW_S, cap=CAP, settle_s=SETTLE_S):
        self.window_s, self.cap, self.settle_s = window_s, cap, settle_s
        self.running = {}
        self.finished = {}

    def update(self, now, jobs, agent_runs, health, queue_at=None):
        """Fold one build's inputs in and return the page part {"window_s", "runs"}."""
        if jobs is not None:
            at = queue_at or now
            self._see(now, {j["k"]: (at - (j.get("ran_s") or 0), self._job(j)) for j in jobs
                            if j.get("state") == "running" and j.get("k")}, agent=False)
        if agent_runs is not None:
            at = agent_runs.get("at") or now
            self._see(now, {AGENT + str(r["run"]): (at - (r.get("ran_s") or 0), self._agent(r))
                            for r in agent_runs.get("running") or () if r.get("run") is not None}, agent=True)
        for key, row in self.finished.items():
            row["status"] = self._status(now, key, row, health)
        self._prune(now)
        return self.payload()

    def warm(self, runs, now):
        """Fold finished history runs (history()["runs"]) in; a run already known keeps its row."""
        for row in runs:
            if row["k"] not in self.running and row["k"] not in self.finished:
                self.finished[row["k"]] = dict(row)
        self._prune(now)

    def payload(self):
        rows = [*self.running.values(), *self.finished.values()]
        return {"window_s": self.window_s, "runs": sorted((dict(r) for r in rows), key=lambda r: (r["started_at"], r["k"]))}

    def _see(self, now, seen, agent):
        for key in [k for k in self.running if k.startswith(AGENT) == agent and k not in seen]:
            row = self.running.pop(key)
            self.finished[key] = dict(row, finished_at=now, status="ended")
        for key, (start, row) in seen.items():
            if key in self.running:
                self.running[key].update(row)
                continue
            self.finished.pop(key, None)
            self.running[key] = dict(row, k=key, started_at=min(start, now), finished_at=None, status="running")

    def _status(self, now, key, row, health):
        if row["status"] == "fail" or key.startswith(AGENT) or health is None:
            return row["status"]
        if health.failed_job(key):
            return "fail"
        return "ok" if now - row["finished_at"] > self.settle_s else row["status"]

    def _prune(self, now):
        keep = sorted(((k, r) for k, r in self.finished.items() if now - r["finished_at"] <= self.window_s),
                      key=lambda kr: kr[1]["finished_at"], reverse=True)[:self.cap]
        self.finished = dict(keep)

    @staticmethod
    def _job(j):
        row = {key: j.get(key) for key in ("host", "line", "lane", "station", "label")}
        if j.get("pr") is not None:
            row["pr"] = j["pr"]
        return row

    @staticmethod
    def _agent(r):
        return {"host": shape.host_id(r.get("host")), "line": r.get("line") or "other", "lane": "agent", "station": "work",
                "label": r.get("label") or "agent run"}


def lines_backward(path, block=BLOCK, max_line=MAX_LINE):
    """Yield the complete lines of a file, newest first, holding one block and one partial line at a time.
    A line longer than max_line is skipped. A missing file yields nothing."""
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return
    with f:
        pos, carry, skip = f.seek(0, os.SEEK_END), b"", False
        while pos > 0:
            n = min(block, pos)
            pos -= n
            f.seek(pos)
            parts = (f.read(n) + carry).split(b"\n")
            carry = parts.pop(0)
            if skip:
                if not parts:
                    carry = b""
                    continue
                parts.pop()
                skip = False
            yield from (line for line in reversed(parts) if line)
            if len(carry) > max_line:
                carry, skip = b"", True
        if carry and not skip:
            yield carry


def first_time(paths, pattern, max_line=MAX_LINE):
    """The time on the first line of the oldest existing file of paths (newest first), or None."""
    for path in reversed(paths):
        try:
            with open(path, "rb") as f:
                return _number(pattern, f.readline(max_line))
        except FileNotFoundError:
            continue
    return None


def job_lane(row):
    """The queue lane of a finished job, as router/heavy.py job_queue_lane names it at admission."""
    named = str(row.get("named_lane") or "").strip().lower()
    if named in NAMED_LANES:
        return named
    if row.get("hotfix"):
        return "hotfix"
    batch = row.get("merge_batch")
    if isinstance(batch, dict) and isinstance(batch.get("project"), str) and batch.get("id"):
        return "batch"
    if row.get("preland") or row.get("kind") == "gate":
        return "gate"
    return named or "work"


def _number(pattern, line):
    m = pattern.search(line)
    return float(m[1]) if m else None


def _parse(line):
    try:
        row = json.loads(line)
    except ValueError:
        return None
    return row if isinstance(row, dict) else None


def job_runs(paths, from_ts, to_ts, task_line=None):
    """Finished routed jobs from the heavy job log (newest file first) that overlap [from_ts, to_ts]."""
    rows = {}
    for path in paths:
        for line in lines_backward(path):
            finished = _number(_FINISHED, line)
            if finished is None:
                continue
            if finished < from_ts - SLACK_S:
                return _job_rows(rows, task_line)
            duration = _number(_DURATION, line) or 0
            if finished < from_ts or finished - duration > to_ts:
                continue
            row = _parse(line)
            if row and row.get("job") and str(row["job"]) not in rows:
                rows[str(row["job"])] = {key: row[key] for key in JOB_FIELDS if key in row}
    return _job_rows(rows, task_line)


def _job_rows(rows, task_line):
    shaped = [dict(row, lane=job_lane(row), ran=row.get("duration_s") or 0) for row in rows.values()]
    out = []
    for j in shape.jobs_from_status({"running": shaped}, None, None, None, None, task_line):
        row = rows[j["k"]]
        finished = float(row["finished_at"])
        out.append(dict(Runs._job(j), k=j["k"], started_at=finished - float(row.get("duration_s") or 0),
                        finished_at=finished, status="ok" if row.get("exit") == 0 else "fail"))
    return out


def agent_runs(paths, from_ts, to_ts, line_of):
    """Ended agent runs from the agent run record (newest file first) that overlap [from_ts, to_ts]."""
    ends, starts = {}, {}
    for path in paths:
        for line in lines_backward(path):
            t = _number(_T, line)
            if t is None:
                continue
            if t < from_ts - AGENT_LOOKBACK_S or (t < from_ts and len(starts) == len(ends)):
                return _agent_rows(ends, starts, to_ts, line_of)
            row = _parse(line)
            run = row and row.get("run")
            if not run:
                continue
            if row.get("event") == "end" and t >= from_ts and run not in ends:
                ends[run] = t
            elif row.get("event") == "start" and run in ends and run not in starts:
                starts[run] = row
    return _agent_rows(ends, starts, to_ts, line_of)


def _agent_rows(ends, starts, to_ts, line_of):
    out = []
    for run, start in starts.items():
        if float(start["t"]) > to_ts:
            continue
        line = line_of(start.get("project") or "", start.get("cmd") or "", start.get("job"))
        row = Runs._agent({"host": start.get("host"), "line": line,
                           "label": shape.job_label({"cmd": start.get("cmd"), "project": line})})
        out.append(dict(row, k=AGENT + str(run), started_at=float(start["t"]), finished_at=ends[run], status="ended"))
    return out


def history(before, span, now, job_paths, agent_paths, hosts, line_of, task_line=None, cap=HISTORY_CAP):
    """Finished runs that overlap [from_ts, to_ts], the span up to before, never older than DAY_S before now.
    job_paths and agent_paths: newest file first. hosts: the host ids the page shows. Over cap runs, the newest
    finishing cap stay and from_ts moves up to the oldest kept end, so the next chunk (before=from_ts) goes on.
    -> {"runs", "from_ts", "to_ts", "oldest_ts", "has_more"}"""
    floor = now - DAY_S
    found = [t for t in (first_time(job_paths, _FINISHED), first_time(agent_paths, _T)) if t is not None]
    oldest = max(min(found, default=now), floor)
    to_ts = min(before, now)
    if to_ts <= floor:
        return {"runs": [], "from_ts": to_ts, "to_ts": to_ts, "oldest_ts": oldest, "has_more": False}
    from_ts = max(to_ts - span, floor)
    runs = sorted((r for r in [*job_runs(job_paths, from_ts, to_ts, task_line),
                               *agent_runs(agent_paths, from_ts, to_ts, line_of)]
                   if r["host"] in hosts and r["finished_at"] >= from_ts and r["started_at"] <= to_ts),
                  key=lambda r: r["finished_at"], reverse=True)
    if len(runs) > cap:
        runs = runs[:cap]
        from_ts = runs[-1]["finished_at"]
    return {"runs": sorted(runs, key=lambda r: (r["started_at"], r["k"])), "from_ts": from_ts, "to_ts": to_ts,
            "oldest_ts": oldest, "has_more": from_ts > oldest}


def answer(query, now, read):
    """GET /factory/river?before=<epoch s>&span=<s> -> (HTTP code, JSON bytes). read(before, span, now) is history()
    on the server's files; span is clamped to SPAN_MIN..SPAN_MAX."""
    q = urllib.parse.parse_qs(query, keep_blank_values=True)
    try:
        before = float(q["before"][-1]) if "before" in q else now
        span = float(q["span"][-1]) if "span" in q else SPAN
    except ValueError:
        return 400, _json({"error": "before and span must be numbers"})
    if not all(math.isfinite(v) and v >= 0 for v in (before, span)):
        return 400, _json({"error": "before and span must be finite and not negative"})
    if before > now + AHEAD_S:
        return 400, _json({"error": "before is in the future"})
    return 200, _json(read(before, min(max(span, SPAN_MIN), SPAN_MAX), now))


def warm_start(runs, read, now, log):
    """Start the river with the last WINDOW_S of finished runs, so a restart does not show an empty river."""
    try:
        runs.warm(read(now, WINDOW_S, now)["runs"], now)
    except Exception as e:
        log("river warm start:", repr(e))


def _json(value):
    return json.dumps(value, separators=(",", ":")).encode()
