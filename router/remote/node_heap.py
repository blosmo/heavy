"""Size the job's default V8 old-space heap on the machine that runs it."""
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys


NODE_HEAP_MARK = "# Node heap helper embedded by Heavy."
MIB = 1024 ** 2


def embed_node_heap(source):
    if source.count(NODE_HEAP_MARK) != 1:
        raise ValueError("expected one Node heap helper marker")
    return source.replace(NODE_HEAP_MARK, Path(__file__).read_text(), 1)


def machine_memory_bytes():
    """Return physical RAM bounded by the cgroup limits inherited by a Linux lease."""
    limits = []
    try:
        if sys.platform == "darwin":
            limits.append(int(subprocess.check_output(
                ["/usr/sbin/sysctl", "-n", "hw.memsize"], timeout=2)))
        else:
            limits.append(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    if sys.platform.startswith("linux"):
        try:
            memberships = Path("/proc/self/cgroup").read_text().splitlines()
        except OSError:
            memberships = []
        for row in memberships:
            parts = row.split(":", 2)
            if len(parts) != 3:
                continue
            _, controllers, group = parts
            if controllers and "memory" not in controllers.split(","):
                continue
            root = Path("/sys/fs/cgroup/memory" if controllers else "/sys/fs/cgroup")
            filename = "memory.limit_in_bytes" if controllers else "memory.max"
            leaf = root / group.lstrip("/")
            for folder in (leaf, *leaf.parents):
                if folder != root and root not in folder.parents:
                    break
                try:
                    limits.append(int((folder / filename).read_text()))
                except (OSError, ValueError):
                    continue
    return min((limit for limit in limits if limit > 0), default=None)


def default_node_heap(env, memory_max_gib=None, *, budget_gib=None):
    """Use the actual job cap when present, otherwise the job budget and local RAM."""
    options = env.get("NODE_OPTIONS", "")
    try:
        flags = shlex.split(options)
    except ValueError:
        return  # Let Node report malformed caller options.
    heap_flags = {"--max-old-space-size", "--max-old-space-size-percentage"}
    if any(flag.partition("=")[0].replace("_", "-") in heap_flags for flag in flags):
        return
    if type(memory_max_gib) is int and memory_max_gib > 0:
        heap_mib = memory_max_gib * 768
    else:
        if type(budget_gib) not in (int, float) or not math.isfinite(budget_gib):
            budget_gib = 4
        heap_mib = int(max(4, budget_gib) * 1024)
        ram_bytes = machine_memory_bytes()
        if ram_bytes is not None:
            heap_mib = min(heap_mib, ram_bytes * 3 // (4 * MIB))
        if not heap_mib:
            return
    default = "--max-old-space-size=%d" % heap_mib
    env["NODE_OPTIONS"] = default + " " + options if options else default
