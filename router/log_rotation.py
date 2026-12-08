"""Rename rotation of the router's append-only JSONL logs.

`path` is renamed to `path.1` once it passes the cap, after the previous `path.1` moves to a dated archive that is
then gzipped. Nothing is truncated or rewritten in place: every line stays in the inode it was appended to, and the
readers that pin (dev, ino) finish `path.1` before they start the new `path`, as they do for any rename rotation.
"""
import fcntl
import gzip
import os
import re
import shutil
import time

_DATED = re.compile(r"\.\d{8}T\d{6}Z(\.gz)?")


def _siblings(path):
    folder, name = os.path.split(os.path.abspath(path))
    return [(entry.path, entry.name[len(name):]) for entry in os.scandir(folder)
            if entry.name.startswith(name + ".") and entry.is_file(follow_symlinks=False)]


def archives(path):
    """The dated archives of path, oldest first."""
    return sorted(sibling for sibling, suffix in _siblings(path) if _DATED.fullmatch(suffix))


def rotate(path, cap_bytes):
    """Rename path to path.1 once it is larger than cap_bytes.

    Returns None when path stayed, else the dated archive the old path.1 moved to ("" when there was none)."""
    try:
        if os.path.getsize(path) <= cap_bytes:
            return None
    except FileNotFoundError:
        return None
    previous, dated = path + ".1", ""
    if os.path.exists(previous):
        dated = "%s.%s" % (path, time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(os.path.getmtime(previous))))
        if os.path.lexists(dated) or os.path.lexists(dated + ".gz"):
            raise FileExistsError(dated)
        os.rename(previous, dated)
    os.rename(path, previous)
    return dated


def compact(path, keep_archives):
    """Gzip the dated archives of path, keep the newest keep_archives, and drop the temporaries of a crashed run."""
    for sibling, suffix in _siblings(path):
        if suffix.endswith(".gz.tmp") and _DATED.fullmatch(suffix[:-4]):
            os.unlink(sibling)
    for archive in archives(path):
        if not archive.endswith(".gz"):
            with open(archive, "rb") as source, gzip.open(archive + ".gz.tmp", "wb") as target:
                shutil.copyfileobj(source, target, 1 << 20)
            os.replace(archive + ".gz.tmp", archive + ".gz")
            os.unlink(archive)
    kept = archives(path)
    for old in kept[:max(0, len(kept) - keep_archives)]:
        os.unlink(old)


def newest(path, limit):
    """The newest `limit` bytes of path.1 followed by path, from a line start, ending after the last newline."""
    chunks = []
    for name in (path, path + ".1"):
        if limit <= 0:
            break
        try:
            with open(name, "rb") as stream:
                size = os.fstat(stream.fileno()).st_size
                stream.seek(max(0, size - limit))
                data = stream.read(min(size, limit))
        except FileNotFoundError:
            continue
        if size > limit:
            data = data.partition(b"\n")[2]
        chunks.append(data[:data.rfind(b"\n") + 1])
        limit -= size
    return b"".join(reversed(chunks))


def rotate_logs(paths, cap_mb, keep_archives, lock_path):
    """Rotate and compact each path under one lock. Returns one event per rotation or error ([] when another run
    holds the lock or the cap is off)."""
    events = []
    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return events
        for path in paths if cap_mb > 0 else ():
            try:
                archived = rotate(path, int(cap_mb * 1048576))
                compact(path, keep_archives)
                if archived is not None:
                    events.append(dict(log=path, rotated_to=path + ".1", archived=archived + ".gz" if archived else None))
            except OSError as error:
                events.append(dict(log=path, error=str(error)))
    return events
