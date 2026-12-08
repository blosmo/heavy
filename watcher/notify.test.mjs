import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { createNotifier } from './notify.mjs';

test('stdout writes one JSON line', async () => {
  const lines = [];
  const r = await createNotifier({ write: line => lines.push(line) }).send('event', 'host down', '#ci');
  assert.equal(r.delivered, true);
  assert.deepEqual(lines.map(JSON.parse), [{ channel: 'event', target: '#ci', text: 'host down' }]);
});

test('a fake webhook receives both channels; an error answer is not delivered', async () => {
  const bodies = [];
  let status = 204;
  const server = createServer((req, res) => { let data = ''; req.on('data', c => { data += c; }); req.on('end', () => { bodies.push(JSON.parse(data)); res.writeHead(status); res.end(); }); });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const url = `http://127.0.0.1:${server.address().port}/hook`;
  try {
    const notifier = createNotifier({ adapter: 'webhook', url });
    assert.equal((await notifier.send('event', 'stalled queue', 'room')).delivered, true);
    assert.equal((await notifier.send('direct', 'money alert', 'room')).delivered, true);
    status = 500;
    const failed = await notifier.send('event', 'x', 'room');
    assert.equal(failed.delivered, false);
    assert.equal(failed.detail, 'HTTP 500');
  } finally { server.close(); }
  assert.deepEqual(bodies.map(b => b.channel), ['event', 'direct', 'event']);
  assert.equal(bodies[1].text, 'money alert');
  assert.equal((await createNotifier({ adapter: 'webhook', url: 'file:///x' }).send('event', 'x', 'room')).delivered, false);
});

test('argv replaces the placeholders and a failing command is not delivered', async () => {
  const calls = [];
  const notifier = createNotifier({ adapter: 'argv', argv: ['/bin/notify', '--to={target}', '{channel}', '{text}'], exec: (file, args) => calls.push([file, args]) });
  assert.equal((await notifier.send('direct', 'a {target}', '#ops')).delivered, true);
  assert.deepEqual(calls, [['/bin/notify', ['--to=#ops', 'direct', 'a {target}']]]);
  const failing = createNotifier({ adapter: 'argv', argv: ['/bin/x'], exec: () => { throw new Error('exit 3'); } });
  assert.deepEqual([(await failing.send('event', 'x', 't')).delivered, (await failing.send('event', 'x', 't')).detail], [false, 'exit 3']);
});

test('ctl maps the channels to its operations and keeps its error', async () => {
  const calls = [];
  const ops = { event: 'events.post', direct: 'direct.send' };
  const notifier = createNotifier({ adapter: 'ctl', ops, ctl: (op, target, text) => calls.push([op, target, text]) });
  await notifier.send('event', 'red main', 'room-1');
  await notifier.send('direct', 'money', 'room-1');
  assert.deepEqual(calls, [['events.post', 'room-1', 'red main'], ['direct.send', 'room-1', 'money']]);
  const refused = createNotifier({ adapter: 'ctl', ops, ctl: () => { throw new Error('telegram_send_failed'); } });
  const r = await refused.send('direct', 'x', 'room-1');
  assert.equal(r.delivered, false);
  assert.equal(r.error.message, 'telegram_send_failed');
});

test('targets and channels are checked', async () => {
  const notifier = createNotifier({ write: () => {} });
  for (const target of ['', '  ', 'a\nb', undefined]) assert.equal((await notifier.send('event', 'x', target)).delivered, false);
  await assert.rejects(notifier.send('sms', 'x', 't'), /unknown notify channel/);
});
