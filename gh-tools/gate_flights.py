"""Which gates wait for which suite runs, so the gate stops a Heavy client that only stale PR targets wait for."""


class Waits:
    """The suite runs (suite_future keys) that one gate waits for; ready once the gate has asked for all of them."""

    def __init__(self, sha, base):
        self.sha, self.base, self.flights, self.ready = sha, base, set(), False
        self.future = None      # the gate's future, once submitted; until then the gate is live and not ready

    def done(self):
        return self.future is not None and self.future.done()

    def stale(self, pr_bases):
        """A new head, a new base branch or a closed PR leaves the target out of pr_bases or at another generation."""
        return self.base is not None and pr_bases.get((self.base.number, self.sha)) != (self.base.ref,
                                                                                         self.base.generation)


def stoppable(waits, pr_bases):
    """The runs that stale PR gates wait for and no live gate does; nothing while a live gate has not asked yet."""
    stale, live = set(), set()
    for wait in waits:
        if wait.stale(pr_bases):
            stale |= wait.flights
        elif not wait.ready:
            return set()
        else:
            live |= wait.flights
    return stale - live
