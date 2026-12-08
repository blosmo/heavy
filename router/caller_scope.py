"""Capture the submitter and its worker identity before Heavy places the run."""

import os
import re
import subprocess
import sys

from site_names import T


def own_cgroup():
    try:
        with open("/proc/self/cgroup") as stream:
            for line in stream:
                if line.startswith("0::"):
                    return line[3:].strip()
    except OSError:
        pass
    return None


def _worker_identity(cgroup):
    try:
        prefix = re.escape(T("{agent}"))
    except (OSError, ValueError):
        return {}
    pattern = re.compile(prefix + r"-w([0-9]+)-j([0-9]+)-[0-9a-f]{8}\.scope")
    for unit in reversed(cgroup):
        if match := pattern.fullmatch(unit):
            return dict(caller_scope=unit, caller_worker=int(match[1]), caller_task=int(match[2]))
    return {}


def _command_output(argv):
    try:
        return subprocess.check_output(argv, stderr=subprocess.DEVNULL, text=True, errors="replace", timeout=1)
    except (OSError, subprocess.SubprocessError):
        return ""


def _darwin_origin(tty):
    parents = {}
    for line in _command_output(["/bin/ps", "-axww", "-o", "pid=,ppid=,comm="]).splitlines():
        fields = line.split(None, 2)
        if len(fields) == 3:
            pid, parent, command = fields
            parents[pid] = parent, os.path.basename(command)
    pid = str(os.getppid())
    command = parents.get(pid, ("", ""))[1]
    shells = {"bash", "dash", "fish", "ksh", "sh", "tcsh", "zsh"}
    if tty and (not command or command.lstrip("-") in shells):
        return "shell"
    labels = {}
    for line in _command_output(["/bin/launchctl", "list"]).splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[0].isdigit() and not re.match(r"0x[0-9a-f]+\.anonymous\.", fields[2]):
            labels[fields[0]] = fields[2]
    own_pid = str(os.getpid())
    if own_pid in labels:
        return labels[own_pid]
    seen = {"1"}
    while pid in parents and pid not in seen:
        if pid in labels:
            return labels[pid]
        seen.add(pid)
        pid = parents[pid][0]
    return command or None


def gate_repo(env):
    slug = env.get("HEAVY_GATE_REPO", "")
    return slug if re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", slug) else None


def _origin(cgroup, env):
    project = env.get("LAND_PROJECT", "")
    if re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", project):
        return "land-" + project
    if gate_repo(env):
        return "cr-pr-gate"
    tty = any(os.isatty(fd) for fd in (0, 1, 2))
    if sys.platform == "darwin":
        return _darwin_origin(tty) or ("land" if env.get("HEAVY_LAND") else "unknown")
    for unit in reversed(cgroup):
        if not unit.endswith((".service", ".scope")) or re.fullmatch(r"user@\d+\.service", unit):
            continue
        if tty and re.fullmatch(r"session-\d+\.scope", unit):
            return "shell"
        return unit
    if env.get("HEAVY_LAND"):
        return "land"
    return "shell" if tty else "unknown"


def caller_identity():
    cgroup = (own_cgroup() or "").split("/")
    return dict(caller_origin=_origin(cgroup, os.environ), **_worker_identity(cgroup))
