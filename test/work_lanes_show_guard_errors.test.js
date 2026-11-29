'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createCcHandlers, createCollector } = require('../main/cc_handlers');

const REASONS = ['disconnected', 'send_rejected', 'timeout', 'daemon_error', 'invalid_full', 'sync_throw', 'other'];
const revision = 'a'.repeat(64);
const detail = lane => ({ type: 'work_lanes.show.ok', detail_revision: revision, lane: { lane_id: lane }, projection: { lane_id: lane } });

function harness(t, workLanesShow, wallNow = () => Date.UTC(2026, 10, 29, 0, 30, 0)) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const logs = []; t.mock.method(console, 'info', entry => logs.push(entry));
  const client = { snapshot: () => ({ work_lanes: { lanes: [] } }), workLanesShow };
  const table = {};
  createCcHandlers({ authorizeLaneShow: () => true, CONFIG: {}, chatStreamClient: client, wallNow }).register(createCollector(table));
  const show = table['chat-stream:work-lanes-show'].handler;
  const flush = () => { t.mock.timers.tick(60000); return logs.filter(item => item.event === 'lane_show_summary').at(-1); };
  return { show, flush, logs };
}

function reasons(summary, expected) {
  assert.deepEqual(summary.error_reasons, Object.fromEntries(REASONS.map(name => [name, expected[name] || 0])));
  assert.equal(summary.misses.error, Object.values(expected).reduce((sum, count) => sum + count, 0),
    'the existing error total is the sum of the named reasons');
}

test('each failure kind lands in its own named bucket and the existing total stays whole', async t => {
  const failures = [
    { type: 'work_lanes.show.error', error: 'Stream disconnected' },
    { type: 'work_lanes.show.error', error: 'Chat stream is not connected' },
    { type: 'work_lanes.show.error', error: 'Server is busy. Try sending again.' },
    { type: 'work_lanes.show.error', error: 'timed_out', message: 'work_lanes.show timed out after 120000ms' },
    { type: 'work_lanes.show.error', error_code: 'lane_not_found', error: 'no such lane' },
    { type: 'work_lanes.show.error', error_code: 'lane_not_found' },
    { type: 'work_lanes.show.error', error_code: 'server_overloaded' },
    new Error('unclassified'),
  ];
  let step = 0;
  const { show, flush } = harness(t, () => Promise.reject(failures[step++]));
  for (let index = 0; index < failures.length; index++) await assert.rejects(show({ sender: {} }, `lane_${index}`, {}));
  const summary = flush();
  reasons(summary, { disconnected: 2, send_rejected: 1, timeout: 1, daemon_error: 3, other: 1 });
  assert.deepEqual(summary.daemon_error_codes, { lane_not_found: 2, server_overloaded: 1 });
});

test('a synchronous throw and an invalid full reply are separate buckets', async t => {
  let step = 0;
  const { show, flush } = harness(t, lane => {
    step++;
    if (step === 1) throw new Error('sync boom');
    return Promise.resolve({ type: 'work_lanes.show.ok', detail_revision: 'short', lane: { lane_id: lane } });
  });
  assert.throws(() => show({ sender: {} }, 'lane_a', {}), /sync boom/);
  await show({ sender: {} }, 'lane_b', {});
  reasons(flush(), { sync_throw: 1, invalid_full: 1 });
});

test('the sender-less path classifies its rejections and sync throws too', async t => {
  let step = 0;
  const { show, flush } = harness(t, () => {
    step++;
    if (step === 1) throw new Error('sync boom');
    return Promise.reject({ type: 'work_lanes.show.error', error: 'Stream disconnected' });
  });
  assert.throws(() => show({}, 'lane_a', {}), /sync boom/);
  await assert.rejects(show({}, 'lane_b', {}));
  reasons(flush(), { sync_throw: 1, disconnected: 1 });
});

test('the real 120 s lane-show bound counts its expiry as a timeout', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const logs = []; t.mock.method(console, 'info', entry => logs.push(entry));
  const client = new (require('../main/chat_stream_client').constructor)(), sent = [];
  client._ws = { readyState: 1, send: raw => sent.push(JSON.parse(raw)) }; client.connected = true;
  client.snapshot = () => ({ work_lanes: { lanes: [] } });
  const table = {};
  createCcHandlers({ authorizeLaneShow: () => true, CONFIG: {}, chatStreamClient: client }).register(createCollector(table));
  const pending = table['chat-stream:work-lanes-show'].handler({ sender: {} }, 'lane_fixture', {}).catch(error => error);
  t.mock.timers.tick(120000);
  assert.equal((await pending).error, 'timed_out');
  t.mock.timers.tick(60000);
  reasons(logs.filter(item => item.event === 'lane_show_summary').at(-1), { timeout: 1 });
});

test('daemon error codes are bounded and never carry free text', async t => {
  const codes = ['lane_not_found', 'x'.repeat(80), 'has space', ...Array.from({ length: 12 }, (_, index) => `code_${index}`)];
  let step = 0;
  const { show, flush } = harness(t, () => Promise.reject({ type: 'work_lanes.show.error', error_code: codes[step++] }));
  for (let index = 0; index < codes.length; index++) await assert.rejects(show({ sender: {} }, `lane_${index}`, {}));
  const summary = flush();
  assert.equal(summary.error_reasons.daemon_error, codes.length);
  assert.ok(Object.keys(summary.daemon_error_codes).length <= 9);
  assert.ok(Object.keys(summary.daemon_error_codes).every(code => /^[a-z0-9_.:-]{1,40}$/i.test(code) || code === 'other_codes'));
  assert.equal(Object.values(summary.daemon_error_codes).reduce((sum, count) => sum + count, 0), codes.length);
});

test('each summary line names its UTC window and counts delta and full replies', async t => {
  let wall = Date.UTC(2026, 10, 29, 0, 30, 5, 250);
  const conditional = { changedAfter: 'cursor_fixture' };
  let step = 0;
  const replies = [detail('lane_a'), { type: 'work_lanes.show.delta', lane_id: 'lane_b' }, { type: 'work_lanes.show.delta', lane_id: 'lane_b' }];
  const { show, flush, logs } = harness(t, () => Promise.resolve(replies[step++]), () => wall);
  await show({ sender: {} }, 'lane_a', {});
  await show({ sender: {} }, 'lane_b', conditional);
  await show({ sender: {} }, 'lane_b', { changedAfter: 'cursor_other' });
  wall = Date.UTC(2026, 10, 29, 0, 31, 5, 250);
  const summary = flush();
  assert.equal(summary.window_start, '2026-11-29T00:30:05.250Z');
  assert.equal(summary.window_end, '2026-11-29T00:31:05.250Z');
  assert.equal(summary.full_replies, 1);
  assert.equal(summary.delta_replies, 2);
  assert.equal(summary.calls, 3);
  assert.equal(logs.filter(item => item.event === 'lane_show_summary').length, 1, 'still one line per window');
});

test('an idle host still logs nothing', async t => {
  const { flush, logs } = harness(t, () => Promise.resolve(detail('lane_a')));
  flush();
  assert.equal(logs.length, 0);
});
