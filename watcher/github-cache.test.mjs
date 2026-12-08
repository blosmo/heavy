import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createGitHubCache, hasRunArtifact } from './github-cache.mjs';

const response = (status, headers, body = '') => `HTTP/2.0 ${status}\r\n${headers}\r\n\r\n${body}`;
test('revalidates unchanged responses and replaces changed responses', async () => {
  const calls = [], statuses = [];
  const replies = [response('200 OK', 'ETag: W/"one"', '{"n":1}'), response('304 Not Modified', 'ETag: W/"one"'), response('200 OK', 'ETag: "two"', '{"n":2}')];
  const gh = createGitHubCache({ request: async (path, etag) => { calls.push([path, etag]); const text = replies.shift(); if (text.includes('304')) throw Object.assign(new Error('304'), { stdout: text }); return text; }, onRequest: (category, status) => statuses.push([category, status]) });
  assert.deepEqual(await gh('a', 'health'), { n: 1 });
  assert.deepEqual(await gh('a', 'health'), { n: 1 });
  assert.deepEqual(await gh('a', 'health'), { n: 2 });
  assert.deepEqual(calls, [['a', undefined], ['a', 'W/"one"'], ['a', 'W/"one"']]);
  assert.deepEqual(statuses, [['health', 200], ['health', 304], ['health', 200]]);
});
test('coalesces concurrent reads and propagates errors without serving stale data', async () => {
  let calls = 0;
  const gh = createGitHubCache({ request: async () => { calls++; if (calls === 1) return response('200 OK', 'ETag: "v"', '{"n":1}'); throw new Error('offline'); } });
  assert.deepEqual(await Promise.all([gh('a'), gh('a')]), [{ n: 1 }, { n: 1 }]);
  assert.equal(calls, 1);
  await assert.rejects(gh('a'), /offline/);
});
test('evicts old entries and does not share mutable responses with callers', async () => {
  const headers = [];
  const gh = createGitHubCache({ maxEntries: 1, request: async (path, etag) => { headers.push([path, etag]); return response('200 OK', `ETag: "${path}"`, '{"items":[1]}'); } });
  const first = await gh('a');
  first.items.push(2);
  assert.deepEqual(await gh('a'), { items: [1] });
  await gh('b');
  await gh('a');
  assert.deepEqual(headers, [['a', undefined], ['a', '"a"'], ['b', undefined], ['a', undefined]]);
});

test('checks all artifact pages and ignores expired artifacts', async () => {
  const calls = [];
  const gh = async path => { calls.push(path); return { artifacts: calls.length === 1 ? Array.from({ length: 100 }, (_, i) => ({ name: `other-${i}` })) : [{ name: 'verdict', expired: false }] }; };
  assert.equal(await hasRunArtifact(gh, 'owner/repo', 1, 'verdict'), true);
  assert.equal(calls.length, 2);
  assert.equal(await hasRunArtifact(async () => ({ artifacts: [{ name: 'verdict', expired: true }] }), 'owner/repo', 1, 'verdict'), false);
  await assert.rejects(hasRunArtifact(async () => ({}), 'owner/repo', 1, 'verdict'), /shape/);
});
