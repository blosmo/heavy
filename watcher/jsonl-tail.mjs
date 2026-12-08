import { open as openFile } from 'node:fs/promises';

const chunkSize = 256 * 1024;
const headBytes = 4096;
const suffixBytes = 4096;
const racyMs = 2000;

async function readAppend(file, size, offset, valid, project) {
  const rows = [];
  let malformed = 0;
  let invalid = 0;
  let committed = offset;
  let parts = [];
  while (offset < size) {
    const buffer = Buffer.allocUnsafe(Math.min(chunkSize, size - offset));
    const { bytesRead } = await file.read(buffer, 0, buffer.length, offset);
    if (!bytesRead) throw new Error('JSONL file shrank during read');
    const data = buffer.subarray(0, bytesRead);
    let start = 0;
    for (let end = data.indexOf(10); end !== -1; end = data.indexOf(10, start)) {
      const line = data.subarray(start, end);
      start = end + 1;
      committed = offset + start;
      if (!line.length && !parts.length) continue;
      const text = parts.length ? Buffer.concat([...parts, line]) : line;
      parts = [];
      let row;
      try { row = JSON.parse(text.toString('utf8')); }
      catch { malformed += 1; continue; }
      if (!valid(row)) { invalid += 1; continue; }
      rows.push(project(row));
    }
    if (start < bytesRead) parts.push(data.subarray(start));
    offset += bytesRead;
  }
  return { committed, rows, malformed, invalid };
}

async function readRange(file, start, end) {
  const buffer = Buffer.alloc(end - start);
  let done = 0;
  while (done < buffer.length) {
    const { bytesRead } = await file.read(buffer, done, buffer.length - done, start + done);
    if (!bytesRead) break;
    done += bytesRead;
  }
  return buffer.subarray(0, done);
}

async function fingerprint(file, offset) {
  return Buffer.concat([await readRange(file, 0, Math.min(headBytes, offset)), Buffer.from([0]),
    await readRange(file, Math.max(0, offset - suffixBytes), offset)]);
}

function unchanged(stat, saved) {
  return stat.size === saved.size && stat.mtimeMs === saved.mtimeMs && stat.ctimeMs === saved.ctimeMs
    && Math.max(saved.mtimeMs, saved.ctimeMs) + racyMs <= saved.seen;
}

async function resumable(file, stat, saved) {
  if (!saved || saved.dev !== stat.dev || saved.ino !== stat.ino || stat.size < saved.size) return false;
  if (stat.size === saved.size && (stat.mtimeMs !== saved.mtimeMs || stat.ctimeMs !== saved.ctimeMs)) return false;
  return (await fingerprint(file, saved.offset)).equals(saved.fingerprint);
}

export function createJsonlTail({ open = openFile, valid = () => true, project = row => row, now = Date.now } = {}) {
  const snapshots = new Map();
  const pending = new Map();

  async function refresh(path) {
    const file = await open(path, 'r');
    let next;
    try {
      const seen = now();
      const stat = await file.stat();
      const cached = snapshots.get(path);
      if (cached && cached.dev === stat.dev && cached.ino === stat.ino && unchanged(stat, cached)) return cached.result;
      const previous = await resumable(file, stat, cached) ? cached : null;
      const added = await readAppend(file, stat.size, previous?.offset ?? 0, valid, project);
      const old = previous?.result;
      const rows = old && added.rows.length ? old.rows.concat(added.rows) : old?.rows ?? added.rows;
      const result = {
        rows,
        malformed: added.malformed + (old?.malformed ?? 0),
        invalid: added.invalid + (old?.invalid ?? 0),
      };
      next = {
        dev: stat.dev, ino: stat.ino, size: stat.size, mtimeMs: stat.mtimeMs, ctimeMs: stat.ctimeMs, seen,
        offset: added.committed, fingerprint: await fingerprint(file, added.committed), result,
      };
    } finally {
      await file.close();
    }
    snapshots.set(path, next);
    return next.result;
  }

  return path => {
    const active = pending.get(path);
    if (active?.waiting) return active.promise;
    const entry = { waiting: true };
    const start = () => { entry.waiting = false; return refresh(path); };
    entry.promise = (active ? active.promise.catch(() => {}).then(start) : start())
      .finally(() => { if (pending.get(path) === entry) pending.delete(path); });
    pending.set(path, entry);
    return entry.promise;
  };
}
