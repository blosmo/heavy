export function batchDecision({ pending, now, lastBatch, firstPending, tick }) {
  if (!Number.isSafeInteger(pending) || pending < 0 || !Number.isFinite(now) || typeof tick !== 'boolean' ||
      (lastBatch !== null && (!Number.isFinite(lastBatch) || lastBatch > now)) ||
      (firstPending !== null && (!Number.isFinite(firstPending) || firstPending > now))) {
    throw new TypeError('Invalid batch decision input');
  }
  if (!tick || pending === 0) return { run: false, reason: !tick ? 'not-tick' : 'empty' };
  if (pending >= 3) return { run: true, reason: 'threshold' };
  const anchor = lastBatch ?? firstPending;
  if (anchor === null) throw new TypeError('A pending queue needs a time anchor');
  return now - anchor >= 24 * 60 * 60 * 1000
    ? { run: true, reason: 'daily' }
    : { run: false, reason: 'waiting' };
}
