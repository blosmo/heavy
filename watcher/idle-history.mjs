import { createReadStream } from 'node:fs';
import { createGunzip } from 'node:zlib';
import { createInterface } from 'node:readline';
import { pipeline } from 'node:stream/promises';
import { appendFile, mkdir, readFile, readdir, rename, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';

const boxKey = /^project:([a-z0-9-]+):box:(bx_[23456789abcdefghjkmnpqrstuvwxyz]{8})$/;
const at = value => Number.isSafeInteger(value) && value > 0;
const startKind = event => {
  if (event?.to !== 'ready') return null;
  if (event.from === 'resetting' && event.event === 'reset_done') return 'reuse';
  if ((event.from === 'baseline' && event.event === 'baseline_done') || (event.from === 'booting' && event.event === 'boot_done')) return 'fresh';
  if (event.from === 'lease-warm' && event.event === 'lease_warm_reclaim') return 'reclaimed';
  return null;
};
const additionalReady = event => event?.event === 'boot_done' || event?.event === 'lease_warm_reclaim';

// Reset holds follow a previous job; baseline holds are newly prepared boxes.
// Registration ends the hold; only a later busy transition confirms assignment.
export function observeBoxHistory(state, router, project, box, history, openHolds = null, onlyKind = null) {
  if (!Array.isArray(history)) return [];
  const records = [];
  const prefix = `${router}:${project}:${box}:`;
  const open = openHolds ?? Object.keys(state.holds).filter(key => key.startsWith(prefix) && !state.holds[key].ended);
  const first = history[0];
  if (first && first.from != null && at(first.at)) {
    for (const hold of open) {
      const start = Number(hold.slice(prefix.length));
      if (!at(start) || start >= first.at || state.holds[hold]?.ended) continue;
      if (history.some(event => event?.at === start && startKind(event))) continue;
      const known = state.holds[hold], kind = known.kind ?? 'reuse';
      const pendingIndex = at(known.pendingEnd) ? history.findIndex(event => event?.at === known.pendingEnd && event.from === 'ready' && (event.to === 'registering' || (event.to === 'idle' && event.event === 'direct_online'))) : -1;
      const result = pendingIndex < 0 ? null : history.slice(pendingIndex + 1).find(event => ['busy', 'ready', 'finished', 'destroying', 'deleted'].includes(event?.to));
      if (pendingIndex >= 0 && !result) continue;
      let reused = null, outcome = 'history_truncated';
      if (result?.to === 'busy') {
        reused = kind === 'reuse' ? true : kind === 'fresh' ? false : null;
        outcome = kind === 'reuse' ? 'job_started' : kind === 'fresh' ? 'first_job_started' : 'reclaimed_job_started';
      } else if (result) outcome = 'assignment_unconfirmed';
      known.ended = true;
      records.push({ type: 'idle_hold_end', id: `${hold}:end`, router, project, box, start, end: known.pendingEnd ?? null, reused, outcome, hold_kind: kind, source: 'router_export_history' });
    }
  }
  for (let i = 0; i < history.length; i++) {
    const start = history[i];
    const kind = startKind(start);
    if (!kind || (onlyKind && (onlyKind === 'additional' ? !additionalReady(start) : onlyKind === 'baseline' ? start.event !== 'baseline_done' : kind !== onlyKind)) || !at(start.at) || start.at < state.startedAt) continue;
    const hold = `${router}:${project}:${box}:${start.at}`;
    let known = state.holds[hold];
    if (!known) {
      known = state.holds[hold] = { started: true, ended: false, kind };
      records.push({ type: 'idle_hold_start', id: `${hold}:start`, router, project, box, start: start.at, hold_kind: kind, source: 'router_export_history' });
    }
    if (known.ended) continue;
    const endIndex = i + 1;
    const end = history[endIndex];
    if (end?.from !== 'ready' || !at(end.at) || end.at < start.at) continue;
    let reused = null, outcome = 'unknown';
    if (end.to === 'destroying' || end.to === 'retiring' || end.to === 'deleted') {
      reused = false; outcome = 'retired';
    } else if (end.to === 'registering' || (end.to === 'idle' && end.event === 'direct_online')) {
      const after = history.slice(endIndex + 1);
      const result = after.find(event => event?.to === 'busy' || event?.to === 'ready' || event?.to === 'finished' || event?.to === 'destroying' || event?.to === 'deleted');
      if (!result) { known.pendingEnd = end.at; continue; }
      if (result.to === 'busy') { reused = kind === 'reuse' ? true : kind === 'fresh' ? false : null; outcome = kind === 'reuse' ? 'job_started' : kind === 'fresh' ? 'first_job_started' : 'reclaimed_job_started'; }
      else { outcome = 'assignment_unconfirmed'; }
    }
    known.ended = true;
    records.push({ type: 'idle_hold_end', id: `${hold}:end`, router, project, box, start: start.at, end: end.at, reused, outcome, hold_kind: kind, source: 'router_export_history' });
  }
  return records;
}

export async function observeExport(state, router, file, onlyKind = null) {
  const records = [];
  const open = new Map();
  for (const [key, value] of Object.entries(state.holds)) {
    if (value.ended || !key.startsWith(`${router}:`)) continue;
    const prefix = key.slice(0, key.lastIndexOf(':'));
    if (!open.has(prefix)) open.set(prefix, []);
    open.get(prefix).push(key);
  }
  const input = createReadStream(file), decompressor = createGunzip();
  const collect = async () => {
    const lines = createInterface({ input: decompressor, crlfDelay: Infinity });
    for await (const line of lines) {
      if (!line.includes(':box:')) continue;
      const entry = JSON.parse(line), match = typeof entry.key === 'string' && boxKey.exec(entry.key);
      if (entry.type !== 'entry' || !match || !entry.value || typeof entry.value !== 'object') continue;
      records.push(...observeBoxHistory(state, router, match[1], match[2], entry.value.history, open.get(`${router}:${match[1]}:${match[2]}`) ?? [], onlyKind));
    }
  };
  await Promise.all([pipeline(input, decompressor), collect()]);
  return records;
}

// routers: the router export names to read (file prefixes <router>-*.ndjson.gz); the caller's config names them.
export async function createIdleHistoryRecorder({ directory, statePath, logPath, routers = [], now = Date.now }) {
  await mkdir(dirname(statePath), { recursive: true, mode: 0o700 });
  let state;
  try { state = JSON.parse(await readFile(statePath, 'utf8')); }
  catch (error) {
    if (error.code !== 'ENOENT') throw error;
    state = { version: 1, startedAt: now(), holds: {}, files: {} };
    await writeFile(`${statePath}.new`, JSON.stringify(state), { mode: 0o600 });
    await rename(`${statePath}.new`, statePath);
  }
  if (state.version !== 1 || !at(state.startedAt) || !state.holds || !state.files) throw new Error('invalid idle history state');
  return async function poll() {
    const files = await readdir(directory);
    for (const router of routers) {
      const candidates = files.filter(name => name.startsWith(`${router}-`) && /^[-a-z0-9.]+\.ndjson\.gz$/i.test(name)).sort();
      // Revisit retained, already-processed snapshots once for previously
      // unrecorded fresh holds; never replay reset holds into current state.
      if (!state.baselineBackfill?.[router]) {
        const next = structuredClone(state);
        const backfill = { startedAt: state.startedAt, holds: {} };
        const rows = [];
        const processed = state.files[router] ? candidates.filter(name => name <= state.files[router]) : [];
        for (const file of processed) rows.push(...await observeExport(backfill, router, join(directory, file), 'baseline'));
        Object.assign(next.holds, backfill.holds);
        next.baselineBackfill ??= {};
        next.baselineBackfill[router] = true;
        if (rows.length) await appendFile(logPath, rows.map(row => JSON.stringify(row)).join('\n') + '\n', { mode: 0o600 });
        await writeFile(`${statePath}.new`, JSON.stringify(next), { mode: 0o600 });
        await rename(`${statePath}.new`, statePath);
        state = next;
      }
      // Backfill ready paths added after the original recorder was deployed.
      if (!state.additionalReadyBackfill?.[router]) {
        const next = structuredClone(state);
        const backfill = { startedAt: state.startedAt, holds: {} };
        const rows = [];
        const processed = state.files[router] ? candidates.filter(name => name <= state.files[router]) : [];
        for (const file of processed) rows.push(...await observeExport(backfill, router, join(directory, file), 'additional'));
        Object.assign(next.holds, backfill.holds);
        next.additionalReadyBackfill ??= {};
        next.additionalReadyBackfill[router] = true;
        if (rows.length) await appendFile(logPath, rows.map(row => JSON.stringify(row)).join('\n') + '\n', { mode: 0o600 });
        await writeFile(`${statePath}.new`, JSON.stringify(next), { mode: 0o600 });
        await rename(`${statePath}.new`, statePath);
        state = next;
      }
      const pending = state.files[router] ? candidates.filter(name => name > state.files[router]) : candidates.slice(-1);
      for (const file of pending) {
        const next = structuredClone(state);
        const rows = await observeExport(next, router, join(directory, file));
        next.files[router] = file;
        if (rows.length) await appendFile(logPath, rows.map(row => JSON.stringify(row)).join('\n') + '\n', { mode: 0o600 });
        await writeFile(`${statePath}.new`, JSON.stringify(next), { mode: 0o600 });
        await rename(`${statePath}.new`, statePath);
        state = next;
      }
    }
  };
}
