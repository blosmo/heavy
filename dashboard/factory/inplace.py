"""The agents' in-place runs for the Agent work station, from the watcher's record (router/agent_run.py).

router/agent_runs.py joins start and end lines from the active file, the legacy .1 file, and the newest dated
archive. This module reads the last TAIL_BYTES of each every EVERY seconds and keeps one summary for the page:
  {"hours", "at",
   "running": [{"run", "line", "job", "label", "cmd", "host", "ran_s", "usual_s", "usual_src"}]  longest first
   "totals": {"runs", "lost", "memory", "longest": {"run", "line", "job", "label", "wall_s"} or None}
   "projects": [{"line", "runs"}]                                               most runs first
   "look": [{"run", "line", "job", "label", "why", "wall_s", "at"}]            newest first, at most LIST_N
   "look_n": the number of runs in "look" before the cut}
A run counts in the window when it ended within the last `hours` or is running. A lost run with no end line
counts by its start time. "look" (rule R137) holds system faults: "lost" (no end record, or the watcher ended
first), "memory" (the record reports an OOM kill), "stop" (the caller stopped the run and left processes in
its scope), and "killed" (other SIGKILL). "line" is the page project: the record's project, else the project of the run's
agent job (rule R138), else "other". "label" is named like a routed job (shape.job_label); "cmd"
is the executable and its first arguments only: the record's command can hold env assignments.
"usual_s" is the median of successful runs. Use the same project and command first, then routed runs of the same
command, then the same project and family. Leave it unset when none has enough samples.
"""
import os
import re
import shlex
import statistics
import sys
import time

import factory_config as config
import shape

sys.path.insert(0, str(config.ROOT / "router"))
try:
    import agent_runs
except ImportError:                     # an installation without the agents' watcher: no in-place part
    agent_runs = None
finally:
    sys.path.pop(0)

HOURS, LIST_N, HEAD_WORDS = 24, 5, 4
COMMAND_MIN, FAMILY_MIN = 5, 20
EVERY, TAIL_BYTES = 15, 8 << 20
PATH = config.HEAVY / "agent-runs.jsonl"
FIELDS = ("run", "t", "end_t", "host", "cmd", "family", "project", "job", "wall_s", "oom_kill", "stopped",
          "leftover_count", "signal")
_latest = None


def cmd_head(cmd):
    """The executable and its first plain arguments, without env assignments, inline code or folders."""
    try:
        words = shlex.split(cmd or "")
    except ValueError:
        words = (cmd or "").split()
    while words and "=" in words[0] and not words[0].startswith("-"):
        words.pop(0)
    out = []
    for w in words[:HEAD_WORDS]:
        if "=" in w or any(c in w for c in " ;&|$`'\"\n"):
            break
        out.append(w.rsplit("/", 1)[-1] or w)
        if w in ("-c", "-e", "--eval"):
            break
    return shape.clean(" ".join(out))[:80] or "command"


def usual_samples(rows, project_of):
    commands, families = {}, {}
    for r in rows:
        if r["end_t"] is None or r["status"] != "done" or r.get("wall_s") is None or fault(r):
            continue
        if not (project := project_of(r)):
            continue
        wall = float(r["wall_s"])
        if cmd := shape.cmd_key(r.get("cmd")):
            commands.setdefault((project, cmd), []).append(wall)
        if family := r.get("family"):
            families.setdefault((project, family), []).append(wall)

    def medians(groups, minimum):
        return {key: (statistics.median(walls), len(walls)) for key, walls in groups.items() if len(walls) >= minimum}

    return medians(commands, COMMAND_MIN), medians(families, FAMILY_MIN)


def summary(rows, now, hours=HOURS, routed_usual=None, line_of=None):
    """routed_usual: shape.usual_from_log(); line_of(project, cmd, job) -> page project."""
    routed_usual = routed_usual or {}
    line_of = line_of or (lambda project, cmd, job: shape.line_of(project))
    since = now - hours * 3600
    running = [r for r in rows if r["status"] == "running"]
    ended = [r for r in rows if r["end_t"] is not None and since <= r["end_t"] <= now]
    lost = [r for r in rows if r["end_t"] is None and r["status"] == "lost"
            and since <= (r.get("t") or 0) <= now]
    lines = {}

    def line_for(r):
        if r["run"] not in lines:
            lines[r["run"]] = line_of(r.get("project") or "", r.get("cmd") or "", r.get("job"))
        return lines[r["run"]]

    def project_for(r):
        line = line_for(r)
        return line if line != "other" else r.get("project")

    commands, families = usual_samples(rows, project_for)

    def base(r):
        line = line_for(r)
        return {"run": r["run"], "line": line, "job": re.sub(r"^task-", "", str(r["job"])) if r.get("job") else None,
                "label": shape.job_label({"cmd": r.get("cmd"), "project": line})}

    def live(r):
        out = dict(base(r), cmd=cmd_head(r.get("cmd")), host=r.get("host"), ran_s=round(max(0, now - (r.get("t") or now))),
                   usual_s=None, usual_src=None)
        project, cmd = project_for(r), shape.cmd_key(r.get("cmd"))
        if usual := commands.get((project, cmd)):
            out.update(usual_s=usual[0], usual_src=f"same project and command: median of {usual[1]} passing in-place runs")
        elif usual := routed_usual.get(cmd):
            out.update(usual_s=usual[0], usual_src=f"same command: median of {usual[1]} passing runs (heavy log)")
        elif usual := families.get((project, r.get("family"))):
            out.update(usual_s=usual[0], usual_src=f"same project and command family: median of {usual[1]} passing in-place runs")
        return out

    window = {r["run"]: r for r in running + ended + lost}.values()
    projects = {}
    for r in window:
        line = base(r)["line"]
        projects[line] = projects.get(line, 0) + 1
    look = sorted(((why, r) for r in window if (why := fault(r))), key=lambda x: -(x[1]["end_t"] or x[1].get("t") or 0))
    done = [r for r in ended if r.get("wall_s") is not None and r["status"] != "lost"]
    longest = max(done, key=lambda r: r["wall_s"], default=None)
    return {
        "hours": hours, "at": now,
        "running": sorted((live(r) for r in running), key=lambda x: -x["ran_s"]),
        "totals": {"runs": len(window), "lost": sum(why == "lost" for why, _ in look),
                   "memory": sum(why == "memory" for why, _ in look),
                   "longest": dict(base(longest), wall_s=longest["wall_s"]) if longest else None},
        "projects": sorted(({"line": k, "runs": v} for k, v in projects.items()), key=lambda x: (-x["runs"], x["line"])),
        "look": [dict(base(r), why=why, wall_s=r.get("wall_s"), at=r["end_t"] or r.get("t")) for why, r in look[:LIST_N]],
        "look_n": len(look),
    }


def fault(r):
    """The system fault of a run, or None: a failing test is normal work, not a fault."""
    if r["status"] == "lost":
        return "lost"
    if r["end_t"] is None:
        return None
    if (r.get("oom_kill") or 0) > 0:
        return "memory"
    if isinstance(r.get("stopped"), int) and (r.get("leftover_count") or 0) > 0:
        return "stop"
    if r.get("signal") == 9:
        return "killed"
    return None


def read(path=PATH, now=None, routed_usual=None, line_of=None):
    now = time.time() if now is None else now
    rows = agent_runs.runs(path, limit=TAIL_BYTES, fields=FIELDS)
    return summary(rows, now, routed_usual=routed_usual, line_of=line_of)


def latest():
    return _latest


def loop(routed_usual=dict, line_of=None):
    """routed_usual returns the routed jobs' current shape.usual_from_log() index."""
    global _latest
    while True:
        start = time.time()
        try:
            _latest = read(PATH, start, routed_usual(), line_of) if agent_runs and os.path.exists(PATH) else None
        except (OSError, ValueError, TypeError, KeyError) as e:
            print(time.strftime("%H:%M:%S"), "in-place runs:", type(e).__name__, flush=True)
        time.sleep(max(1, EVERY - (time.time() - start)))
