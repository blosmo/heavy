"""The PR gate's half of the merge-batch trigger: one request file that a systemd path unit watches.

The gate writes the request when the landing branch gets a new tip and when the gate of a merge-batch revert PR
settles (the batch merges that PR on its next tick). pipeline/merge_batch.py --wake claims the request and drops it
only after a tick that settled, so a request written while the batch waits for its merge-batch turn is kept.
"""
import json
import os
import tempfile
from pathlib import Path

REVERT_PREFIX = 'revert/batch-'
FINAL = ('success', 'failure', 'error')


class Wake:
    def __init__(self, request):
        self.request = Path(request)
        self.tip = None
        self.reverts = set()

    def seen(self, tip, prs):
        """One gate pass: the landing branch tip and the open PRs."""
        self.reverts = {pr['head']['sha'] for pr in prs if (pr['head'].get('ref') or '').startswith(REVERT_PREFIX)}
        if tip and tip != self.tip:
            self.write(tip, 'landing')
            self.tip = tip

    def posted(self, sha, state):
        if sha in self.reverts and state in FINAL:
            self.write(sha, 'revert gate ' + state)

    def write(self, sha, why):
        self.request.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile('w', dir=self.request.parent, prefix='.batch-request-', delete=False) as out:
            json.dump({'sha': sha, 'why': why}, out)
        os.replace(out.name, self.request)
