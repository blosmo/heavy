export function createGitHubCache({ request, onRequest = () => {}, maxEntries = 1000, maxBytes = 32 * 1024 * 1024 }) {
  const entries = new Map();
  const pending = new Map();
  let bytes = 0;
  return async function gh(path, category = 'other') {
    if (pending.has(path)) return pending.get(path);
    const task = (async () => {
      const previous = entries.get(path);
      let result;
      try {
        result = await request(path, previous?.etag);
      } catch (error) {
        if (!/^HTTP\/[\d.]+ 304\b/.test(error.stdout ?? '')) { onRequest(category, 'error', path); throw error; }
        result = error.stdout;
      }
      const match = /^(HTTP\/[\d.]+\s+(\d+)[^\r\n]*)(?:\r?\n)([\s\S]*?)\r?\n\r?\n([\s\S]*)$/.exec(result);
      if (!match) throw new Error('github_response_format');
      const status = Number(match[2]);
      onRequest(category, status, path);
      if (status === 304) {
        if (!previous) throw new Error('github_304_without_cache');
        entries.delete(path); entries.set(path, previous);
        return previous.body;
      }
      if (status !== 200) throw new Error(`github_${status}`);
      const body = JSON.parse(match[4]);
      const etag = /^etag:\s*(.+?)\s*$/im.exec(match[3])?.[1];
      if (previous) { entries.delete(path); bytes -= previous.size; }
      const size = Buffer.byteLength(match[4]);
      if (etag && size <= maxBytes) { entries.set(path, { etag, body, size }); bytes += size; }
      while (entries.size > maxEntries || bytes > maxBytes) {
        const key = entries.keys().next().value;
        bytes -= entries.get(key).size;
        entries.delete(key);
      }
      return body;
    })();
    pending.set(path, task);
    try { return structuredClone(await task); } finally { pending.delete(path); }
  };
}

export async function hasRunArtifact(gh, repo, runId, name) {
  for (let page = 1; page <= 100; page++) {
    const result = await gh(`repos/${repo}/actions/runs/${runId}/artifacts?per_page=100&page=${page}`);
    if (!Array.isArray(result.artifacts)) throw new Error('github_artifacts_shape');
    if (result.artifacts.some(item => item.name === name && !item.expired)) return true;
    if (result.artifacts.length < 100) return false;
  }
  throw new Error('github_artifacts_pagination');
}
