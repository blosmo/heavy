"""Merge-batch handbacks: a settled red merge batch (its bisect done) that reverted a culprit or escalated hands the
event back to the owning agent, and the engine records the delivery in the batch record's `handback`
(<state>/batches/<tip>.json, pipeline/merge_batch.py). Every status but "delivered" means the agent was not told,
so the page flags it in the Bisect and revert panel and the status line. The same records are the batch runs of a
project whose merge batch runs in Heavy's engine (runs)."""
import json
import os
from pathlib import Path
import sys

import reds
import shape

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pipeline"))
try:
    from merge_batch import handback_event
finally:
    sys.path.pop(0)

LABELS = {"failed": "handback failed: not sent to agent", "unconfigured": "no handback configured: not sent to agent"}


def flags(records):
    """Merge-batch records -> one flag per record whose owed handback (merge_batch.handback_event, the engine's own
    rule) did not reach its agent, newest first: {project, tip, id, culprit, pr, event, status, label, error, at}."""
    out = []
    for record in records:
        event = handback_event(record)
        if event is None:
            continue
        handback = record.get("handback") if isinstance(record.get("handback"), dict) else {}
        if handback.get("key") != event["key"]:
            handback = {}
        status = handback.get("status") or "missing"
        if status == "delivered":
            continue
        culprit = (record["recovery"].get("culprits") or [{}])[0]
        out.append({"project": record.get("project"), "tip": record.get("tip"), "id": record.get("id"),
                    "culprit": culprit.get("sha"), "pr": culprit.get("pr"), "event": event["event"],
                    "status": status, "label": LABELS.get(status, "handback missing"),
                    "error": handback.get("error") and shape.clean(handback["error"]), "at": record.get("completedAt") or ""})
    return sorted(out, key=lambda f: f["at"], reverse=True)


_RECORDS = {}


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def records(project, now, seen=None):
    """The records of a batch project changed in the last reds.OPEN_DAYS days. One stat per record."""
    if project.get("type") != "batch" or not project.get("state"):
        return []
    try:
        entries = list(os.scandir(Path(project["state"]) / "batches"))
    except OSError:
        return []
    out = []
    for entry in entries:
        try:
            mtime = entry.stat().st_mtime_ns
        except OSError:
            continue
        if not entry.name.endswith(".json") or now - mtime / 1e9 > reds.OPEN_DAYS * 86400:
            continue
        if seen is not None:
            seen.add(entry.path)
        if _RECORDS.get(entry.path, (None,))[0] != mtime:
            _RECORDS[entry.path] = (mtime, _read(entry.path))
        if isinstance(record := _RECORDS[entry.path][1], dict):
            out.append(record)
    return out


def scan(now, projects):
    """The flags of the batch projects' records changed in the last reds.OPEN_DAYS days."""
    found, seen = [], set()
    for project in projects.values():
        found += records(project, now, seen)
    for path in set(_RECORDS) - seen:
        del _RECORDS[path]
    return flags(found)


def runs(project, now):
    """The project's merge-batch records as GitHub Actions batch runs, newest first: the shape that
    server.verdicts_for and landings.batch_history read. green and flaky post ci-cd/batch success
    (merge_batch.status_of), every other settled verdict failure."""
    out = []
    for record in records(project, now):
        if not isinstance(record.get("id"), str) or not record.get("tip") or not record.get("startedAt"):
            continue
        done = record.get("completedAt")
        out.append({"databaseId": record["id"], "displayTitle": record["id"], "headSha": record["tip"],
                    "status": "completed" if done else "in_progress",
                    "conclusion": ("success" if record.get("verdict") in ("green", "flaky") else "failure") if done else None,
                    "createdAt": record["startedAt"], "startedAt": record["startedAt"],
                    "updatedAt": done or record["startedAt"]})
    return sorted(out, key=lambda run: run["createdAt"], reverse=True)


def engine_runs(now, projects):
    """server.S["gh"] entries of the projects whose merge batch runs in Heavy's engine: their records as runs."""
    out = {}
    for line, project in projects.items():
        if project.get("engine_batch") and project.get("type") == "batch":
            found = runs(project, now)
            out[line] = {"runs": found[:10], "runs_all": found, "jobs": {}, "err": None, "at": now}
    return out
