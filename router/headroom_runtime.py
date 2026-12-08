"""Process identities and job registrations on the caller."""

from contextvars import ContextVar
from functools import lru_cache, wraps
import json
import os
import socket
import stat
import time


_processes = ContextVar("caller_processes", default=None)


def process_passes(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        token = _processes.set(LinuxProcesses())
        try:
            return function(*args, **kwargs)
        finally:
            _processes.reset(token)
    return wrapped


def next_process_pass():
    _processes.set(LinuxProcesses())


@lru_cache(maxsize=1)
def linux_clock():
    try:
        with open("/proc/stat") as stream:
            boot = next(int(line.split()[1]) for line in stream if line.startswith("btime "))
        return boot, os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, StopIteration):
        return None


def process_table():
    if linux_clock() is not None:
        return _processes.get() or LinuxProcesses()


class LinuxProcesses:
    def __init__(self):
        self.rows = {}

    def get(self, pid):
        if pid in self.rows:
            return self.rows[pid]
        try:
            with open(f"/proc/{pid}/stat", "rb") as stream:
                fields = stream.read().rpartition(b") ")[2].split()
            state = fields[0].decode("ascii")
            boot, hz = linux_clock()
            start = time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(boot + int(fields[19]) // hz))
            row = state, " ".join(start.split())
            if state != "Z":
                self.rows[pid] = row
            return row
        except (OSError, ValueError, IndexError, OverflowError):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return None
            except OSError:
                pass
            return "?", None


def same_file(first, second):
    return (first.st_dev, first.st_ino, first.st_mtime_ns) == (second.st_dev, second.st_ino, second.st_mtime_ns)


def prune_dead(path, opened, row, hostname):
    if not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid():
        return
    if row.get("caller_hostname", hostname) != hostname:
        return
    if same_file(opened, os.lstat(path)):
        os.unlink(path)


def registrations(directory, exclude=None, *, prune=False):
    out = []
    try:
        names = os.listdir(directory)
    except OSError:
        return out
    hostname = socket.gethostname() if prune and not os.path.islink(directory) else None
    for name in names:
        path = os.path.join(directory, name)
        if not name.endswith(".json") or path == exclude:
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd) as stream:
                opened = os.fstat(stream.fileno()) if hostname else None
                row = json.load(stream)
            pid = row.get("pid") if isinstance(row, dict) else None
            if type(pid) is not int or pid <= 0:
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                if opened is not None:
                    prune_dead(path, opened, row, hostname)
                continue
            out.append(row)
        except (OSError, ValueError, OverflowError):
            continue
    return out
