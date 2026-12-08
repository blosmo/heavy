"""The `tests` step of a PR gate: which test files run, and in which Heavy jobs.

The project file's gate.tests names folders (`roots`) and one command. A test file is a regular file directly in a
root whose name matches TEST_FILES. A PR runs the test files that import or read a path of its test merge diff
(reach.py), in up to TEST_SHARDS jobs of about SHARD_SECONDS each, by the seconds the gate has measured per file.

A PR cannot shrink its own tests. The gate selects with its own release code and the project file of the base
tip, so a PR's change to either one does not change its own selection; the tests that name those files run. The
command comes from the PR's tree, so a change to a file that the command names, a diff of more than MAX_PATHS
paths and a diff that Git cannot give run every test file. The gate reads blobs with `git cat-file` and runs no
code of the PR to select. A file name goes to the command as one argument, never
through a shell; a test file whose name is outside SAFE fails the gate.
"""
import hashlib
import json
import math
import os
import posixpath
import re
from fnmatch import fnmatchcase
from typing import NamedTuple

import reach

TEST_FILES = ('test_*.py', '*.test.mjs', '*.test.js')
TEST_SHARDS = 8
SHARD_SECONDS = 100
FILE_SECONDS = 5.0      # a file the gate has not timed, when the project file gives no fileSeconds
MAX_PATHS = 300
SAFE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]*\Z')
FILE_MODES = {'100644', '100755'}
# The command prints one line per file: the position of the file among its arguments (from 1) and its seconds.
# A log is the PR's own output, so the gate reads numbers from it and no name.
TIMED = re.compile(r'^gate-tests: (\d{1,6}) exit -?\d+ in (\d{1,6}(?:\.\d+)?) s$', re.M)


class Plan(NamedTuple):
    shards: tuple       # the files of each Heavy job
    full: str           # why every test file runs, or ''
    rejected: tuple     # test files whose names the gate gives to no command
    digest: str         # of the command and the files: another selection of the same trees is another verdict


def digest(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()[:16]


def tree_files(git, tree):
    """{path: blob} of the regular files of a tree."""
    raw = git('ls-tree', '-r', '-z', '--full-tree', tree, text=False)
    out = {}
    for entry in os.fsdecode(raw).split('\0'):
        if entry:
            meta, path = entry.split('\t', 1)
            mode, kind, oid = meta.split()
            if kind == 'blob' and mode in FILE_MODES:
                out[path] = oid
    return out


def cat_file(run, git_dir, oids):
    """{oid: text} for the blobs that decode as UTF-8, from one `git cat-file --batch`."""
    if not oids:
        return {}
    data = run(['git', '--git-dir', str(git_dir), 'cat-file', '--batch'], capture_output=True,
               input=''.join(oid + '\n' for oid in oids).encode(), timeout=300).stdout or b''
    out, at = {}, 0
    while at < len(data):
        end = data.index(b'\n', at)
        header, at = data[at:end].split(), end + 1
        if len(header) == 3:
            size = int(header[2])
            try:
                out[header[0].decode()] = data[at:at + size].decode()
            except UnicodeDecodeError:
                pass
            at += size + 1
    return out


def test_files(roots, files):
    folders = {root.rstrip('/') for root in roots}
    return sorted(path for path in files if posixpath.dirname(path) in folders
                  and any(fnmatchcase(posixpath.basename(path), glob) for glob in TEST_FILES))


def every_test(changed, argv):
    """Why the diff runs every test file, or ''."""
    if changed is None:
        return 'Git gave no diff'
    named = {posixpath.normpath(arg) for arg in argv}
    for path in changed:
        if path in named:
            return f'it changes the test command ({path})'
    return f'it changes {len(changed)} paths' if len(changed) > MAX_PATHS else ''


def shards(tests, price):
    """Up to TEST_SHARDS lists of about SHARD_SECONDS each: the longest file first, onto the lightest list."""
    count = max(1, min(TEST_SHARDS, math.ceil(sum(map(price, tests)) / SHARD_SECONDS)))
    loads = [[0.0, []] for _ in range(count)]
    for path in sorted(tests, key=lambda one: (-price(one), one)):
        lightest = min(loads, key=lambda load: load[0])
        lightest[0] += price(path)
        lightest[1].append(path)
    return tuple(tuple(sorted(paths)) for _, paths in loads if paths)


def plan(tests, files, changed, read, seconds):
    """The Plan of one test merge. `tests` is the side's gate_project.Tests, `files` the merge tree's {path: blob},
    `changed` the paths of its diff (None: unknown), read(blobs) gives {blob: text}, `seconds` {path: seconds}."""
    found = test_files(tests.roots, files)
    full = every_test(changed, tests.argv)
    if not full:
        texts = read([files[path] for path in found])
        found = reach.affected(found, changed, lambda test: texts.get(files[test]), files)
    safe = [path for path in found if all(SAFE.match(part) for part in path.split('/'))]
    return Plan(shards(safe, lambda path: float(seconds.get(path) or tests.file_seconds)), full,
                tuple(sorted(set(found) - set(safe))), digest([tests.argv, found]))


def refusal(planned):
    """What the status says of a test file that the gate gives to no command, or ''."""
    if not planned.rejected:
        return ''
    name = posixpath.basename(planned.rejected[0])
    return f'tests: rename {name if SAFE.fullmatch(name) else json.dumps(name)} (unsafe file name)'


def timings(log_text, files):
    """{test path: seconds} from the log of the job that ran `files`."""
    out = {}
    for index, seconds in TIMED.findall(log_text):
        if 1 <= int(index) <= len(files):
            out[files[int(index) - 1]] = float(seconds)
    return out
