"""Keep branch heads and exact reverts out of the PR queues."""
import concurrent.futures
import re


REVERTS = re.compile(r'^This reverts commit ([0-9a-f]{40})\.?$', re.M)


def reverted(git, branch, head, merge_tree):
    """The commit on branch that the PR undoes exactly, or None.

    A `This reverts commit X` line in a PR commit names a candidate; it is no proof. The proof: X is on the branch,
    and reverting X on the branch tip (a merge of X^1 with X as the base) gives the PR's own test merge tree.
    """
    messages = git('log', '--format=%B', f'refs/heads/{branch}..{head}', check=False) or ''
    for sha in dict.fromkeys(REVERTS.findall(messages)):
        if git('merge-base', '--is-ancestor', sha, f'refs/heads/{branch}', check=False) is None:
            continue
        undone = git('merge-tree', '--write-tree', '--merge-base', sha, f'refs/heads/{branch}', sha + '^1',
                     check=False)
        if undone and undone.split()[0] == merge_tree:
            return sha
    return None


def pools(pr_suites, pr_targets):
    """Return separate pools for PR work and protected-branch work: a head never waits behind a PR."""
    return (concurrent.futures.ThreadPoolExecutor(pr_suites), concurrent.futures.ThreadPoolExecutor(pr_targets),
            concurrent.futures.ThreadPoolExecutor(pr_targets), concurrent.futures.ThreadPoolExecutor(pr_suites))
