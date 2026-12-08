"""The Git tree of what a job runs: HEAD plus uncommitted and untracked (not ignored) changes.

Pending computes it in a thread while the job queues and runs, so it adds no wait to a job that queues or runs
for more than the time git needs (48 s once on a checkout with 1,162 untracked files; 40 to 160 ms on agent trees).
The id is a real Git tree id, so a job on a dirty work tree and a later job on the commit of the same content get
the same id. It is computed in a temporary copy of the index; the real index and HEAD are not touched. `git add`
writes the changed files as loose objects into the repository (git gc removes them).
"""

import os
import shutil
import subprocess
import tempfile
import threading
import time

TIMEOUT_S = 30.0


def _git(root, args, env, timeout):
    return subprocess.run(["git", "-C", root] + args, capture_output=True, text=True, env=env, timeout=timeout)


def tree_facts(root, timeout=TIMEOUT_S):
    """-> {"id": tree of the work tree, "head": tree of HEAD, "changed": changed paths, "s": seconds}, or
    {"error": ...}. Never raises."""
    t0 = time.time()
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    try:
        head = _git(root, ["rev-parse", "--verify", "--quiet", "HEAD^{tree}"], env, timeout).stdout.strip()
        if len(head) != 40:
            return {"error": "no_head"}
        status = _git(root, ["status", "--porcelain=v1", "-z", "--untracked-files=all"], env, timeout)
        if status.returncode:
            return {"error": "status_%d" % status.returncode}
        changed = sum(1 for entry in status.stdout.split("\0") if len(entry) > 3 and entry[2] == " ")
        tree = head
        if changed:
            index = _git(root, ["rev-parse", "--git-path", "index"], env, timeout).stdout.strip()
            index = index if os.path.isabs(index) else os.path.join(root, index)
            with tempfile.TemporaryDirectory(prefix="heavy-tree-") as folder:
                scratch = os.path.join(folder, "index")
                if os.path.exists(index):
                    shutil.copyfile(index, scratch)
                env = dict(env, GIT_INDEX_FILE=scratch)
                left = max(0.1, timeout - (time.time() - t0))
                if _git(root, ["add", "-A", "--", "."], env, left).returncode:
                    return {"error": "add", "head": head, "changed": changed}
                tree = _git(root, ["write-tree"], env, left).stdout.strip()
        return {"id": tree, "head": head, "changed": changed, "s": round(time.time() - t0, 3)}
    except (OSError, subprocess.SubprocessError) as error:
        return {"error": type(error).__name__}


class Pending:
    """tree_facts(root) in a daemon thread; result() waits for it at most `wait` seconds."""

    def __init__(self, root, timeout=TIMEOUT_S):
        self.facts = None
        self.thread = threading.Thread(target=self._run, args=(root, timeout), daemon=True, name="heavy-tree")
        self.thread.start()

    def _run(self, root, timeout):
        self.facts = tree_facts(root, timeout)

    def result(self, wait=TIMEOUT_S):
        self.thread.join(wait)
        return self.facts if self.facts is not None else {"error": "pending"}
