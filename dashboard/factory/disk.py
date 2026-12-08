"""Disk use of linuxbox (rule R100): is development work slowed by the disk?

Read on linuxbox itself (the dashboard runs there), from the kernel only:
  wait %       /proc/pressure/io "some" avg60 (rule R101/R102): the share of the last minute when at least one
               task on the host waited on the disk. This is the bar: on NVMe the busy % understates what slows jobs.
  free GB      statvfs of / (what df shows as Avail)
  busy %       /proc/diskstats io_ticks of the NVMe disk: the share of the last minute the disk had a request in flight
  stall %      the agents' cgroup io.pressure "full avg60": the share of the last minute when every agent process
               waited on the disk (what slows development work)
  CI share %   bytes read + written by the CI cgroup / (CI + agents), over the last minute (io.stat)
History: one point a minute for 60 minutes.
The parsers are pure functions; DiskSampler holds the state.
"""
import os
import re
import time

AGENTS_CG = "/sys/fs/cgroup/user.slice/user-1001.slice"   # agent (Agent and its agents)
CI_CG = "/sys/fs/cgroup/user.slice/user-1000.slice"       # provision: the CI job slice (crjobs.slice is inside it)
WINDOW_S = 60
HISTORY_S = 3600
_WHOLE = re.compile(r"^(nvme\d+n\d+|sd[a-z]+|vd[a-z]+)$")


def diskstats_ticks(text, dev=None):
    """/proc/diskstats -> (device, io_ticks ms). dev None: the whole disk with the most io_ticks (no partitions)."""
    best = None
    for line in (text or "").splitlines():
        f = line.split()
        if len(f) < 13:
            continue
        name = f[2]
        if dev and name != dev or not dev and not _WHOLE.match(name):
            continue
        try:
            ticks = int(f[12])
        except ValueError:
            continue
        if best is None or ticks > best[1]:
            best = (name, ticks)
    return best


def psi_full(text):
    """cgroup io.pressure -> {"avg10", "avg60"} of the "full" line, or None."""
    return psi_line(text, "full")


def psi_some(text):
    """/proc/pressure/io -> {"avg10", "avg60"} of the "some" line, or None."""
    return psi_line(text, "some")


def psi_line(text, kind):
    for line in (text or "").splitlines():
        if line.startswith(kind + " "):
            out = {}
            for kv in line.split()[1:]:
                k, _, v = kv.partition("=")
                if k in ("avg10", "avg60"):
                    try:
                        out[k] = float(v)
                    except ValueError:
                        pass
            return out if "avg60" in out else None
    return None


def io_bytes(text):
    """cgroup io.stat -> bytes read + written over all devices, or None."""
    total, seen = 0, False
    for m in re.finditer(r"\b[rw]bytes=(\d+)", text or ""):
        total += int(m.group(1))
        seen = True
    return total if seen else None


def busy_pct(t0, ticks0, t1, ticks1):
    if t1 <= t0 or ticks1 < ticks0:
        return None
    return round(min(100.0, 100.0 * (ticks1 - ticks0) / ((t1 - t0) * 1000.0)), 1)


def share_pct(ci0, ag0, ci1, ag1):
    if None in (ci0, ag0, ci1, ag1):
        return None
    dc, da = ci1 - ci0, ag1 - ag0
    if dc < 0 or da < 0 or dc + da <= 0:
        return None
    return round(100.0 * dc / (dc + da))


def _free(path="/"):
    """statvfs -> (free GB for normal users, size GB), as df shows Avail and Size; None on error."""
    try:
        v = os.statvfs(path)
    except OSError:
        return None
    return round(v.f_bavail * v.f_frsize / 1e9), round(v.f_blocks * v.f_frsize / 1e9)


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


class DiskSampler:
    """Call sample() every few seconds; snapshot() gives the page numbers."""

    def __init__(self, read=_read, agents_cg=AGENTS_CG, ci_cg=CI_CG, dev=None, free=_free):
        self.read, self.agents_cg, self.ci_cg, self.dev, self.free_fn = read, agents_cg, ci_cg, dev, free
        self.raw = []        # (t, ticks, ci bytes, agents bytes) of the last ~70 s
        self.psi = None
        self.sys_psi = None  # host-wide io pressure "some"
        self.free = None     # (free GB, size GB)
        self.hist = []       # [t, stall %, busy %], one a minute
        self.err = None

    def sample(self, now=None):
        now = time.time() if now is None else now
        d = diskstats_ticks(self.read("/proc/diskstats"), self.dev)
        if not d:
            self.err = "no disk in /proc/diskstats"
            return
        self.dev = self.dev or d[0]
        self.psi = psi_full(self.read(os.path.join(self.agents_cg, "io.pressure")))
        self.sys_psi = psi_some(self.read("/proc/pressure/io"))
        self.free = self.free_fn()
        self.raw.append((now, d[1], io_bytes(self.read(os.path.join(self.ci_cg, "io.stat"))),
                         io_bytes(self.read(os.path.join(self.agents_cg, "io.stat")))))
        self.raw = [r for r in self.raw if now - r[0] <= WINDOW_S + 15]
        self.err = None
        if not self.hist or now - self.hist[-1][0] >= 60:
            s = self.snapshot(now, with_history=False)
            if s and s.get("stall_pct") is not None:
                self.hist.append([round(now), s["stall_pct"], s.get("busy_pct")])
        self.hist = [h for h in self.hist if now - h[0] <= HISTORY_S]

    def _base(self, now):
        """The oldest raw sample at most a window old (the numbers cover up to the last minute)."""
        old = [r for r in self.raw if now - r[0] <= WINDOW_S + 5]
        return (old[0], self.raw[-1]) if len(old) >= 2 else (None, None)

    def _minute_busy(self):
        newest, ticks = self.raw[-1][:2]
        start = newest - WINDOW_S
        for i in range(len(self.raw) - 2, -1, -1):
            older, before = self.raw[i][:2]
            newer, after = self.raw[i + 1][:2]
            if not 0 < newer - older <= 15 or after < before:
                return None
            if older <= start:
                at_start = before + (after - before) * (start - older) / (newer - older)
                return busy_pct(start, at_start, newest, ticks)
        return None

    def snapshot(self, now=None, with_history=True):
        now = time.time() if now is None else now
        if not self.raw or now - self.raw[-1][0] > 60:
            return None
        a, b = self._base(now)
        out = {"dev": self.dev, "busy_pct": self._minute_busy(), "ci_share_pct": None, "window_s": None,
               "stall_pct": (self.psi or {}).get("avg60"), "stall10_pct": (self.psi or {}).get("avg10"),
               "wait_pct": (self.sys_psi or {}).get("avg60"), "wait10_pct": (self.sys_psi or {}).get("avg10"),
               "free_gb": (self.free or (None, None))[0], "size_gb": (self.free or (None, None))[1]}
        if a:
            out["ci_share_pct"] = share_pct(a[2], a[3], b[2], b[3])
            out["window_s"] = round(b[0] - a[0])
        if with_history:
            out["history"] = [h for h in self.hist if now - h[0] <= HISTORY_S]
        return out
