"""S3 batch control, the window half. Pure.

The window of a batch at `tip` is (base, tip]: every first-parent landing after the base. Rule (from the
App kit's select, the engine that runs one full batch per push today):
  last   the newest finished batch on the first-parent path with a test verdict (green, flaky, red)
  green  the newest finished batch on the path with a green or flaky verdict
  covered the newest commit on the path, newer than `last`, that a finished batch marked covered
  base = covered, else last (unless it was red: then the window reaches back to green), else green, else the
         root of the path. A red window stays open until a green or flaky batch covers it.
One batch is in flight per project, at the newest tip (rules.json batch.inFlight, batch.atNewestTip).
"""
from .rules import get as rule

TEST_VERDICTS = ('green', 'flaky', 'red')
BASE_VERDICTS = ('green', 'flaky')


def window(chain, verdicts, covered, limit=50):
    """chain: first-parent commits of the tip, newest first (chain[0] is the tip).
    verdicts: [{tip, verdict, lane, completedAt}] of finished batches; covered: commits marked covered.
    Returns {base, landings, last, green, covered}."""
    if not rule('batch.atNewestTip') or rule('batch.inFlight') != 1:
        raise ValueError('rules.json: one batch in flight at the newest tip')
    on_path = set(chain)
    ordered = sorted((v for v in verdicts if v.get('tip') in on_path), key=lambda v: v.get('completedAt') or '', reverse=True)
    last = next((v for v in ordered if v.get('verdict') in TEST_VERDICTS and v.get('lane') != 'bisect'), None)
    green = next((v for v in ordered if v.get('verdict') in BASE_VERDICTS), None)
    newest_covered = None
    for sha in chain[:limit]:
        if last and sha == last['tip']:
            break
        if sha in covered:
            newest_covered = sha
            break
    base = newest_covered or (last['tip'] if last and last['verdict'] != 'red' else None) or (green and green['tip']) or chain[-1]
    landings = chain.index(base) if base in chain else None
    return {'base': base, 'landings': landings, 'last': last and last['tip'], 'green': green and green['tip'],
            'covered': newest_covered}
