import test from 'node:test';
import assert from 'node:assert/strict';
import { createShadowMonitor } from './shadow-watch-policy.mjs';

test('archives no more often than ten minutes and rolls every project back at the rate floor', async () => {
  let time = 1000000, low = false; const writes = [], posts = [];
  const monitor = createShadowMonitor({ projects: ['a', 'b', 'c'], now: () => time,
    get: async () => ({ mode: 'shadow', latest: { snapshot: { rateRemaining: low ? 1499 : 1500 } } }),
    request: async (path, method) => { posts.push([path, method]); return { ok: true, status: 200 }; },
    archive: async value => writes.push(value),
  });
  assert.equal((await monitor()).archived, true);
  time += 599999; assert.equal((await monitor()).archived, false);
  low = true; time++; const result = await monitor();
  assert.equal(result.archived, true); assert.equal(writes.length, 2);
  assert.equal(posts.length, 3); assert.ok(posts.every(([path, method]) => path.endsWith('mode=off') && method === 'POST'));
  assert.equal(result.pendingOff, false);
});

test('failed switch remains latched and retries when the next sample has no rate', async () => {
  let attempts = 0;
  const monitor = createShadowMonitor({ projects: ['a'], now: () => 1000000,
    get: async () => ({ mode: 'shadow', latest: { snapshot: { rateRemaining: attempts ? null : 100 } } }),
    request: async () => { attempts++; return { ok: attempts > 1, status: attempts > 1 ? 200 : 409 }; }, archive: async () => {},
  });
  assert.equal((await monitor()).pendingOff, true);
  assert.equal((await monitor()).pendingOff, false);
  assert.equal(attempts, 2);
});

test('active pool reads live rate and alerts without invoking legacy rollback', async () => {
  const posts = [];
  const monitor = createShadowMonitor({ projects:['web'], now:()=>1_000_000,
    get: async path => path.startsWith('/router/pools') ? {snapshot:{rateRemaining:1200}} : {mode:'on',latest:{snapshot:{rateRemaining:4000}}},
    request: async path => { posts.push(path); return {status:200,ok:true}; }, archive: async () => {} });
  const result = await monitor();
  assert.equal(result.rates.web, 1200);
  assert.deepEqual(result.rateAlerts, ['web']);
  assert.deepEqual(posts, []);
});
