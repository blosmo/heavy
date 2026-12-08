"""Identify generated Git mirror caches and their borrowers."""
import glob
import hashlib
import os
from pathlib import Path
import re
import stat


MIRROR_CACHE_MARK = "# Mirror cache helper embedded by Heavy."


def embed_mirror_cache(source):
    if source.count(MIRROR_CACHE_MARK) != 1:
        raise ValueError("expected one mirror cache helper marker")
    return source.replace(MIRROR_CACHE_MARK, Path(__file__).read_text(), 1)


def disposable_mirror_name(name):
    return re.fullmatch(r"remote-ref__[0-9a-f]{40}\.git", name) is not None


def copy_borrows_mirror(base, mirror):
    """Match alternates by object directory, including relative paths and aliases."""
    target = os.stat(os.path.join(mirror, "objects"))
    with os.scandir(os.path.join(base, "wt")) as copies:
        for copy in copies:
            if not copy.is_dir(follow_symlinks=False):
                continue
            git = os.path.join(copy.path, ".git")
            objects = os.path.join(git, "objects")
            try:
                if not stat.S_ISDIR(os.lstat(git).st_mode) or os.path.lexists(os.path.join(git, "commondir")):
                    return True
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(os.path.join(objects, "info", "alternates"), flags), "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        return True
                    for line in stream:
                        alternate = os.fsdecode(line.rstrip(b"\r\n"))
                        if alternate.startswith('"'):
                            return True
                        if alternate:
                            try:
                                if os.path.samestat(os.stat(os.path.join(objects, alternate)), target):
                                    return True
                            except FileNotFoundError:
                                continue
            except FileNotFoundError:
                continue
    return False


def mac_mirror_snapshot(path, git_seed_run, *, inventory=True):
    """Identify the exact generated mirror. Unknown refs and borrowed objects stay."""
    if (not os.path.isdir(path) or os.path.realpath(path) != path
            or os.stat(path).st_uid != os.getuid()
            or os.path.lexists(os.path.join(path, "objects", "info", "alternates"))):
        return None
    generated = {"HEAD", "config", "description", "hooks", "info", "objects", "refs", "packed-refs",
                 "shallow", "branches", "heavy-import.index"}
    with os.scandir(path) as entries:
        for entry in entries:
            if not inventory and entry.name == "gc.log" and entry.is_file(follow_symlinks=False):
                continue
            if entry.name not in generated or entry.is_symlink():
                return None
    with os.scandir(os.path.join(path, "objects")) as entries:
        if any(entry.is_symlink() for entry in entries):
            return None
    pack = os.path.join(path, "objects", "pack")
    if glob.glob(os.path.join(pack, "*.keep")) or glob.glob(os.path.join(pack, "*.promisor")):
        return None
    hooks = os.path.join(path, "hooks")
    if os.path.lexists(hooks) and (os.path.islink(hooks) or not os.path.isdir(hooks)
                                   or any(not name.endswith(".sample") for name in os.listdir(hooks))):
        return None
    config = git_seed_run(path, ["config", "--local", "--no-includes", "--name-only", "--list"], timeout=10)
    generated_keys = {b"core.repositoryformatversion", b"core.filemode", b"core.bare", b"core.checkstat",
                      b"core.trustctime", b"core.ignorecase", b"core.precomposeunicode", b"gc.auto"}
    if set(config.stdout.lower().splitlines()) - generated_keys:
        return None
    refs = git_seed_run(path, ["for-each-ref", "--format=%(refname) %(objectname)"], timeout=10).stdout.splitlines()
    for row in refs:
        ref, oid = row.split()
        if ref != b"refs/heavy/" + oid:
            return None
    if not inventory:
        return {}
    ids = git_seed_run(path, ["cat-file", "--batch-all-objects", "--batch-check=%(objectname)"], timeout=20)
    objects = sorted(set(ids.stdout.decode("ascii").splitlines()))
    if not objects or not all(re.fullmatch(r"[0-9a-f]{40}", oid) for oid in objects):
        return None
    fingerprint = hashlib.sha256(b"\n".join(refs) + b"\n\n" + "\n".join(objects).encode("ascii")).hexdigest()
    return {"fingerprint": fingerprint, "objects": objects}
