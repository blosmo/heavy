"""Find terminal failed outputs superseded by a collected rerun or a landing of the agent task that ran them
(router/agent_hooks.py: task_of, task_landed)."""
from bisect import bisect_right
from datetime import datetime
from functools import lru_cache
import math
import re

import agent_hooks
from placement import read_history
from remote.cr_remote import FAILED_OUTPUT_TTL_S, FAILED_OUTPUT_GRACE_S


def finished(row):
    stamp = row.get("finished_at")
    if type(stamp) in (float, int) and math.isfinite(stamp):
        return stamp
    try:
        return datetime.fromisoformat(row["ts"]).timestamp() + float(row["duration_s"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0


def valid_attempt(job):
    return isinstance(job, str) and re.fullmatch(r"[0-9]{14}-[0-9a-f]{4}", job) is not None


def rerun_keys(row):
    root = row.get("root_job")
    if valid_attempt(root):
        yield ("attempt-group", root)
    identity = tuple(row.get(field) for field in ("repo", "worktree", "task"))
    if not all(isinstance(value, str) and value for value in identity):
        return
    key = row.get("output_rerun_key")
    if isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key):
        yield ("same-run", *identity, key)
    elif key is None:
        command = row.get("cmd")
        proof = row.get("proof_reconcile")
        pulls = proof.get("pull_paths") if isinstance(proof, dict) else None
        if (isinstance(command, str) and 0 < len(command) < 1000
                and isinstance(pulls, list) and pulls and all(isinstance(path, str) for path in pulls)):
            yield ("legacy-run", *identity, row.get("cwd"), command, tuple(sorted(pulls)))


def eligible(rows, hosts, now, task_of, landing):
    """task_of(row) -> the agent task of a job or None; landing(task) -> the times its work landed."""
    successes = {}
    failures = []
    for row in rows:
        job = row.get("job")
        if not valid_attempt(job) or row.get("command_ended") is not True:
            continue
        ended = finished(row)
        if not now - FAILED_OUTPUT_GRACE_S <= ended <= now:
            continue
        copy_result = row.get("copy_back")
        copy_back = copy_result.get("ok") if isinstance(copy_result, dict) else None
        if row.get("host") in hosts and type(row.get("command_exit")) is int and row["command_exit"] != 0 and copy_back is False:
            failures.append((ended, row))
        elif type(row.get("command_exit")) is int and row["command_exit"] == row.get("exit") == 0 and copy_back is True:
            for key in rerun_keys(row):
                successes.setdefault(key, []).append((ended, job))
    for matches in successes.values():
        matches.sort()
    landings = lru_cache(maxsize=None)(landing)
    selected = {}
    for ended, row in failures:
        if now - ended < FAILED_OUTPUT_TTL_S:
            continue
        evidence = []
        for key in rerun_keys(row):
            matches = successes.get(key, ())
            index = bisect_right(matches, (ended, "￿"))
            if index < len(matches):
                at, witness = matches[index]
                if at <= now - FAILED_OUTPUT_TTL_S:
                    evidence.append((at, "rerun", witness))
        task = task_of(row)
        if not evidence and task is not None:
            evidence.extend((at, "landed", str(task)) for at in landings(task)
                            if ended < at <= now - FAILED_OUTPUT_TTL_S)
        if evidence:
            at, kind, witness = min(evidence)
            selected.setdefault(row["host"], []).append(dict(
                job=row["job"], exit=row["command_exit"], at=at, kind=kind, witness=witness))
    return selected


@lru_cache(maxsize=1)
def for_cleanup(log, home, hosts, now):
    return eligible(read_history([log]), hosts, now, lambda row: agent_hooks.task_of(row, home),
                    lambda task: agent_hooks.task_landed(task, home))
