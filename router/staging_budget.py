"""Bound the router's own attempt staging, preserving active jobs."""
import contextlib
import fcntl
import json
import os
import re
import shutil
import stat
import time

JOB = re.compile(r'^\d{14}-[0-9a-f]{4}(?:-reconcile)?$')
DEFAULT_CAP = 2 * 1024 * 1024 * 1024
# A reservation covers bounded console, proof snapshots, and bounded reconciliation.
DEFAULT_RESERVATION = 256 * 1024 * 1024


def _size(path):
    total = 0
    def fail(error):
        raise error
    for root, dirs, files in os.walk(path, followlinks=False, onerror=fail):
        total += os.lstat(root).st_size
        linked = [name for name in dirs if os.path.islink(os.path.join(root, name))]
        for name in linked:
            total += os.lstat(os.path.join(root, name)).st_size
        dirs[:] = [name for name in dirs if name not in linked]
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except FileNotFoundError:
                continue
    return total


def live_jobs(running):
    live = set()
    try:
        names = os.listdir(running)
    except FileNotFoundError:
        return live
    for name in names:
        if not name.endswith('.json'):
            continue
        try:
            with open(os.path.join(running, name)) as source:
                entry = json.load(source)
            os.kill(int(entry['pid']), 0)
            job = entry.get('job')
            if isinstance(job, str):
                live.add(job)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return live


class Budget:
    def __init__(self, parent, running, cap=DEFAULT_CAP, reservation=DEFAULT_RESERVATION):
        self.parent = os.path.abspath(parent)
        self.running = running
        self.cap = int(cap)
        self.reservation = int(reservation)
        self.handles = {}
        self.inodes = {}
        self.evicted = []
        if self.cap <= 0 or self.reservation <= 0:
            raise ValueError('invalid staging budget')

    @contextlib.contextmanager
    def _locked(self):
        os.makedirs(self.parent, mode=0o700, exist_ok=True)
        if os.path.islink(self.parent):
            raise ValueError('unsafe staging root')
        with open(os.path.join(self.parent, '.budget.lock'), 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _entries(self):
        for name in os.listdir(self.parent):
            if name == '.budget.lock':
                continue
            path = os.path.join(self.parent, name)
            try:
                st = os.lstat(path)
                if stat.S_ISDIR(st.st_mode):
                    yield name, path, st.st_mtime_ns, _size(path)
                else:
                    yield name, path, st.st_mtime_ns, st.st_size
            except FileNotFoundError:
                continue

    @staticmethod
    def _active(path):
        lease_path = os.path.join(path, '.active')
        try:
            fd = os.open(lease_path, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
            lease = os.fdopen(fd, 'r+')
        except FileNotFoundError:
            return False
        except OSError:
            return True
        try:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
        finally:
            lease.close()

    def acquire(self, job):
        if not JOB.fullmatch(job):
            raise ValueError('invalid job id')
        with self._locked():
            active = live_jobs(self.running)
            entries = []
            for name, path, stamp, size in self._entries():
                busy = (not JOB.fullmatch(name) or not os.path.isdir(path) or os.path.islink(path) or
                        name.removesuffix('-reconcile') in active or self._active(path))
                entries.append((stamp, name, path, size, busy))
            # A live lease reserves its whole budget even before it writes bytes.
            used = sum(max(size, self.reservation) if busy else size for _, _, _, size, busy in entries)
            for _, name, path, size, busy in sorted(entries):
                if used + self.reservation <= self.cap:
                    break
                if not busy and name != job:
                    shutil.rmtree(path)
                    self.evicted.append(name)
                    used -= size
            if used + self.reservation > self.cap:
                return False
            path = os.path.join(self.parent, job)
            if os.path.lexists(path):
                return False
            os.mkdir(path, 0o700)
            handle = open(os.path.join(path, '.active'), 'a')
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.handles[job] = handle
            st = os.lstat(path)
            self.inodes[job] = (st.st_dev, st.st_ino)
            return True

    def adopt(self, job, fd):
        """Recover an inherited, still-locked lease after a router re-exec."""
        if not JOB.fullmatch(job):
            raise ValueError('invalid job id')
        path = os.path.join(self.parent, job, '.active')
        st = os.lstat(path)
        actual = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (actual.st_dev, actual.st_ino):
            raise ValueError('lease does not match staging directory')
        self.handles[job] = os.fdopen(fd, 'a')
        directory = os.lstat(os.path.dirname(path))
        self.inodes[job] = (directory.st_dev, directory.st_ino)

    def release(self, job, delete=True):
        if not JOB.fullmatch(job):
            raise ValueError('invalid job id')
        with self._locked():
            handle = self.handles.pop(job, None)
            if handle is None:
                return False
            path = os.path.join(self.parent, job)
            expected = self.inodes.pop(job, None)
            try:
                try:
                    current = os.lstat(path)
                except FileNotFoundError:
                    current = None
                if delete and current and stat.S_ISDIR(current.st_mode) and (current.st_dev, current.st_ino) == expected:
                    shutil.rmtree(path)
            finally:
                handle.close()
            return True


def prune_proof_manifests(directory, now=None):
    """Remove router manifests after seven days without following links."""
    cutoff = (time.time() if now is None else now) - 7 * 24 * 60 * 60
    try:
        entries = os.scandir(directory)
    except FileNotFoundError:
        return
    with entries:
        for entry in entries:
            if not entry.name.endswith('.json') or not JOB.fullmatch(entry.name[:-5]):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                    os.unlink(entry.path)
            except FileNotFoundError:
                pass
