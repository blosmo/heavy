"""The enrolled project of a job's checkout, matched by its origin remote.

heavy takes from it the default comparison ref of a managed job: `origin/<branch>`, the branch the site enrolls
for the project (site_config.enrolled()). An explicit `--git-base` takes precedence.
"""
from functools import lru_cache
import os
import re
import subprocess

import site_config
from git_seed_common import git_copy_env

def remote_url(root, remote="origin", *, scrubbed=False):
    needs_scrub = scrubbed and bool(os.environ.keys() - git_copy_env().keys())
    return _remote_url(os.path.abspath(root), remote, needs_scrub)


@lru_cache(maxsize=128)
def _remote_url(root, remote, scrubbed):
    env = git_copy_env() if scrubbed else os.environ
    try:
        result = subprocess.run(["git", "-C", root, "remote", "get-url", remote], capture_output=True, check=True,
                                timeout=20, env=dict(env, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0"))
    except subprocess.CalledProcessError:
        return ""
    return result.stdout.decode().strip()


def repo_slug(root):
    """owner/name of the git origin of root, or None."""
    if not root:
        return None
    try:
        match = re.search(r"[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", remote_url(root))
        return match.group(1) if match else None
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None


def default_git_base(root, enrolled=None):
    """`origin/<enrolled branch>` of the project whose GitHub repository is root's origin, else None."""
    slug = repo_slug(root)
    if not slug:
        return None
    rows = site_config.enrolled() if enrolled is None else enrolled
    return next(("origin/" + row["branch"] for row in rows.values() if row["github"].lower() == slug.lower()), None)


def fetch_git_base(root, branch):
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", branch):
        return False
    refspec = "+refs/heads/%s:refs/remotes/origin/%s" % (branch, branch)
    try:
        return subprocess.run(
            ["git", "-C", root, "fetch", "--no-tags", "--no-prune", "--no-recurse-submodules",
             "--no-write-fetch-head", "--refmap=", "origin", refspec],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            env=dict(os.environ, GIT_TERMINAL_PROMPT="0"), timeout=10,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
