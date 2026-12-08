"""Copy-back through a stage: rsync writes job outputs into a fresh folder, publish() moves them into place.

Each destination is opened one component at a time without following links, from the caller's folder or an
allowed env folder, so a link in the destination path stops the copy-back before anything moves. publish() checks
every entry before it moves the first one. A caller entry that the copy would replace is moved to
.heavy-replaced-<job> when it changed after the job started or has another type.
"""

import datetime
import errno
import fcntl
import hashlib
import os
import stat

FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


class Refused(ValueError):
    """The copy-back would write through a link or outside every allowed folder; nothing was published."""


def lock(folder, root):
    """Block until no other copy-back into root runs; the lock is held until the returned descriptor is closed."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    name = hashlib.sha256(os.fsencode(os.path.realpath(root))).hexdigest() + ".lock"
    fd = os.open(os.path.join(folder, name), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _under(path, base):
    return path == base or path.startswith(base.rstrip("/") + "/")


def _job_start(job_id):
    try:
        return datetime.datetime.strptime(job_id[:14], "%Y%m%d%H%M%S").timestamp()
    except ValueError:
        return 0.0


def _child(parent, name, shown, create=False):
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    try:
        return os.open(name, FOLDER, dir_fd=parent)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
            raise Refused("%s is a symbolic link or not a folder" % shown)
        raise


def _walk(anchor, parts, create=False):
    fd = os.open(anchor, FOLDER & ~os.O_NOFOLLOW)
    try:
        for index, part in enumerate(parts):
            child = _child(fd, part, os.path.join(anchor, *parts[:index + 1]), create)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _kind(st):
    return stat.S_IFMT(st.st_mode) if st is not None else None


def resolve_anchor(path, anchors):
    """Where a copy-back to path starts, as (real folder, components below it). The folder is the deepest prefix
    of path that first resolves to one of anchors, so links above an anchor are followed and a link below it,
    even one back to the same anchor, is left for the no-follow walk to refuse."""
    reals, seen, found = {os.path.realpath(folder) for folder in anchors}, set(), None
    parts = os.path.normpath(path).split("/")
    for cut in range(1, len(parts) + 1):
        real = os.path.realpath("/".join(parts[:cut]) or "/")
        if real in reals and real not in seen:
            seen.add(real)
            found = real, parts[cut:]
    if found is None:
        raise Refused("%s is outside the work tree and every allowed output folder" % path)
    return found


def refusal(path, anchors, is_file):
    """Why a copy-back to path would be refused with what exists now, or None. Job start checks env pulls with
    this, so a path it admits is refused later only if a link appears in it during the job."""
    try:
        real, parts = resolve_anchor(path, anchors)
        try:
            os.close(_walk(real, parts[:-1] if is_file else parts))
        except FileNotFoundError:
            pass
    except (Refused, OSError) as error:
        return str(error)
    return None


class CopyBack:
    """One job's copy-back into root and its allowed env folders."""

    def __init__(self, job_id, root, env_roots):
        self.job, self.root, self.env_roots = job_id, root, [path for path in env_roots if path]
        self.started = _job_start(job_id)
        self.stages = set()
        self.landed, self.replaced = [], []

    def place(self, destination):
        """The stage path to give rsync instead of destination, and the folder that destination's files are
        compared with (--compare-dest)."""
        folder = destination.endswith("/")
        under_root = _under(os.path.normpath(destination), os.path.normpath(self.root))
        anchor, parts = resolve_anchor(destination, [self.root] if under_root else self.env_roots)
        stage = [".heavy-stage-" + self.job]
        folders = parts if folder else parts[:-1]
        os.close(_walk(anchor, stage + folders, create=True))
        self.stages.add(anchor)
        staged = os.path.join(anchor, *(stage + parts))
        return staged + ("/" if folder else ""), os.path.join(anchor, *folders)

    def staged(self):
        """The stage folders made so far."""
        return [os.path.join(anchor, ".heavy-stage-" + self.job) for anchor in sorted(self.stages)]

    def publish(self):
        """Move every staged entry into place. Raises Refused before the first move, or OSError after a partial
        one; self.landed names what is in place."""
        for moving in (False, True):
            for anchor in sorted(self.stages):
                source, target = _walk(anchor, [".heavy-stage-" + self.job]), _walk(anchor, [])
                try:
                    self._merge(source, target, anchor, [], moving)
                finally:
                    os.close(source)
                    os.close(target)

    def _merge(self, source, target, anchor, parts, moving):
        for name in sorted(os.listdir(source)):
            if name.startswith(".heavy-partial-"):
                continue
            rel = parts + [name]
            new = os.stat(name, dir_fd=source, follow_symlinks=False)
            try:
                old = os.stat(name, dir_fd=target, follow_symlinks=False)
            except FileNotFoundError:
                old = None
            if _kind(new) == stat.S_IFDIR and _kind(old) == stat.S_IFLNK:
                raise Refused("%s is a symbolic link" % os.path.join(anchor, *rel))
            if _kind(new) == _kind(old) == stat.S_IFDIR:
                inner_source = _child(source, name, name)
                try:
                    inner_target = _child(target, name, os.path.join(anchor, *rel))
                    try:
                        self._merge(inner_source, inner_target, anchor, rel, moving)
                    finally:
                        os.close(inner_target)
                finally:
                    os.close(inner_source)
                continue
            if not moving:
                continue
            if old is not None and (_kind(old) != _kind(new) or old.st_ctime >= self.started):
                backup = _walk(anchor, [".heavy-replaced-" + self.job] + parts, create=True)
                try:
                    os.rename(name, name, src_dir_fd=target, dst_dir_fd=backup)
                finally:
                    os.close(backup)
                self.replaced.append(os.path.join(anchor, ".heavy-replaced-" + self.job, *rel))
            os.rename(name, name, src_dir_fd=source, dst_dir_fd=target)
            self.landed.append(os.path.join(anchor, *rel))
