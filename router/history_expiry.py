"""Seven-day expiry of closed router log generations and of finished PR gate logs and work exports.

Router logs: the candidates are only the generations that the router closed, `<log>.1` and the dated archives
`<log>.<UTC stamp>.gz` of the logs that cleanup.py rotates (router/log_rotation.py). The current log is never
opened, truncated or removed. Removal holds the rotation lock, so a rename rotation cannot put a fresh `.1` in place
between the age check and the unlink; while another run holds the lock, the generations stay for the next pass. A
`.1` is aged by its mtime, the time of its last line. A dated archive is aged by the stamp in its name, the mtime of
the `.1` it was, because compaction gives the archive a new mtime.

PR gate (gh-tools/pr_gate.py): in the default state folder and in each repos/<owner>/<repo> folder, the files
`logs/*.log` and the folders in `work/` (git archive exports, regenerable) whose own mtime is older than the cutoff.
An export with a process in it, a mount, or a link stays. results.json and the rest of the gate state stay.

Every path derives from the router data folder: its logs, its rotation lock and its sibling cr-pr-gate folder, so
a run with a test or fixture data folder never reaches the live stores. A dry run reads only: it takes no lock and
removes nothing.
"""
import calendar
import contextlib
import fcntl
import os
import shutil
import time

import log_rotation
from remote.cr_remote import contains_mount, copy_has_process

DAYS = 7
LOGS = ("jobs.log", "jobs-timing.log", "queue.log", "cleanup.log")


def allocated(path):
    """Allocated bytes of a file, or of a folder and everything in it (links are not followed)."""
    total = os.lstat(path).st_blocks * 512
    if os.path.isdir(path) and not os.path.islink(path):
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_blocks * 512
                except FileNotFoundError:
                    continue
    return total


def log_generations(log, cutoff):
    """The closed generations of log whose newest line is older than cutoff."""
    old = []
    previous = log + ".1"
    if os.path.isfile(previous) and not os.path.islink(previous) and os.lstat(previous).st_mtime < cutoff:
        old.append(previous)
    for archive in log_rotation.archives(log):
        stamp = archive[len(log) + 1:len(log) + 17]
        if archive.endswith(".gz") and calendar.timegm(time.strptime(stamp, "%Y%m%dT%H%M%SZ")) < cutoff:
            old.append(archive)
    return old


def gate_folders(root):
    """The default gate state folder and each repos/<owner>/<repo> folder. A link anywhere on the way is not followed."""
    if os.path.islink(root) or not os.path.isdir(root):
        return []
    folders, repos = [root], os.path.join(root, "repos")
    if os.path.isdir(repos) and not os.path.islink(repos):
        for owner in sorted(os.scandir(repos), key=lambda e: e.name):
            if owner.is_dir(follow_symlinks=False):
                folders += sorted(e.path for e in os.scandir(owner.path) if e.is_dir(follow_symlinks=False))
    return folders


def gate_entries(folder, cutoff):
    """(kind, path) of the logs and work exports of one gate state folder that are older than cutoff."""
    found = []
    for kind, sub in (("gate-log", "logs"), ("gate-work", "work")):
        path = os.path.join(folder, sub)
        if os.path.islink(path) or not os.path.isdir(path):
            continue
        for entry in sorted(os.scandir(path), key=lambda e: e.name):
            if entry.is_symlink() or entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                continue
            if (entry.is_dir(follow_symlinks=False) if kind == "gate-work"
                    else entry.is_file(follow_symlinks=False) and entry.name.endswith(".log")):
                found.append((kind, entry.path))
    return found


def sweep(out, store, listing, dry):
    """Remove the entries that listing() returns; an error in one store leaves the other stores to run."""
    try:
        entries = listing()
    except (OSError, ValueError) as error:
        out["errors"].append("%s: %s" % (store, error))
        return
    for kind, path in entries:
        remove(out, kind, path, dry)


def remove(out, kind, path, dry):
    try:
        if kind == "gate-work" and (contains_mount(path) or copy_has_process(path)):
            out["kept"].append(dict(kind=kind, path=path, reason="in use"))
            return
        size = allocated(path)
        if not dry:
            if kind == "gate-work":
                shutil.rmtree(path)
            else:
                os.unlink(path)
        out["deleted"].append(dict(kind=kind, path=path, bytes=size))
    except (OSError, ValueError) as error:
        out["errors"].append("%s: %s" % (path, error))


def expire(data, dry, now=None):
    """Remove (or, dry, list) the closed generations of the router logs in data and the gate entries in its sibling
    cr-pr-gate folder that are older than DAYS."""
    cutoff = (time.time() if now is None else now) - DAYS * 86400
    logs, gate_root = [os.path.join(data, name) for name in LOGS], os.path.join(os.path.dirname(data), "cr-pr-gate")
    out = {"kind": "history", "dry": dry, "days": DAYS, "deleted": [], "kept": [], "errors": []}
    with contextlib.ExitStack() as stack:
        held = dry
        if not dry:
            try:
                fcntl.flock(stack.enter_context(open(os.path.join(data, "log-rotate.lock"), "a")),
                            fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except BlockingIOError:
                out["skipped_logs"] = "log rotation in progress"
            except OSError as error:
                out["errors"].append(str(error))
        for log in logs if held else ():
            sweep(out, log, lambda: [("log-generation", p) for p in log_generations(log, cutoff)], dry)
    try:
        folders = gate_folders(gate_root)
    except OSError as error:
        out["errors"].append(str(error))
        folders = []
    for folder in folders:
        sweep(out, folder, lambda: gate_entries(folder, cutoff), dry)
    out["bytes"] = sum(row["bytes"] for row in out["deleted"])
    return out
