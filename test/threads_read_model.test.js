'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const { readThreadList, readThreadContext, readTimelinePage, readAssistantHistoryPage } = require('../renderer/next/threads_read_model');

test('list preserves projected destination, state, activity and missing lane context', () => {
  const rows = readThreadList(wire.list);
  assert.equal(rows[0].id, wire.list.threads[0].thread_id);
  assert.equal(rows[1].canonicalThreadId, rows[0].id);
  assert.equal(rows[1].mergedInto, rows[0].id);
  assert.equal(rows[1].threadState, 'finished');
  assert.equal(rows[0].waiting, false);
  assert.equal(rows[0].lastVisibleAt, '2026-12-20T03:00:06Z');
  assert.equal(rows[0].laneState, 'none');
  assert.ok(rows.every(row => !Object.hasOwn(row, 'appendTarget')));
  const redacted = structuredClone(wire.list); delete redacted.threads[0].filing;
  assert.equal(readThreadList(redacted)[0].laneState, 'unknown');
});

test('filing lane resolves only from current authorized inventory', () => {
  const list = structuredClone(wire.list); list.threads[0].filing.home_lane = 'lane-a';
  const inventory = { lanes: [{ lane_id: 'lane-a', title: 'Home' }] };
  assert.deepEqual([readThreadList(list, { inventory, inventoryCurrent: true })[0].lane,
    readThreadList(list, { inventory, inventoryCurrent: true })[0].laneState], ['Home', 'known']);
  for (const options of [{ inventory, inventoryCurrent: false }, { inventory: { lanes: [] }, inventoryCurrent: true }]) {
    const result = readThreadList(list, options)[0];
    assert.equal(result.laneState, 'unknown'); assert.equal(result.homeLaneId, 'lane-a');
    assert.notEqual(result.lane, 'No lane');
  }
});

test('writable target requires a fresh show with v1 capability for the selected thread', () => {
  const id = wire.show.thread_id;
  assert.equal(readThreadContext(wire.show, id).appendTarget, null);
  assert.deepEqual(readThreadContext(wire.show, id, { fresh: true }).appendTarget, wire.show.append_target);
  assert.equal(readThreadContext(wire.stale_show, id, { fresh: true }).appendTarget, null);
  assert.equal(readThreadContext({ ...wire.show, append_protocol: undefined }, id, { fresh: true }).appendTarget, null);
  assert.equal(readThreadContext({ ...wire.show, merged_into: 'other', canonical_thread_id: 'other' }, id, { fresh: true }).appendTarget, null);
  assert.throws(() => readThreadContext(wire.show, 'other', { fresh: true }), /Invalid/);
});

test('timeline keeps full body, author, pointer, attribution and opaque continuation', () => {
  const page = readTimelinePage(wire.timeline);
  assert.equal(page.entries.length, 6);
  assert.equal(page.entries[0].text, 'Both checks passed.\nReady.');
  assert.equal(page.entries[0].author, wire.timeline.entries[0].author);
  assert.deepEqual(page.entries[0].pointer, wire.timeline.entries[0].pointer);
  assert.equal(page.entries[0].requestId, wire.timeline.entries[0].request_id);
  assert.equal(page.entries[2].kind, 'event');
  assert.equal(page.entries[3].sourceMissing, true);
  assert.equal(page.entries[3].author, 'unknown');
  assert.equal(page.entries[3].preview, true);
  assert.deepEqual(page.nextKey, wire.timeline.next_key);
  assert.throws(() => readTimelinePage({ ...wire.timeline, next_key: ['bad'] }), /cursor/);
});

test('earlier assistant history keeps its source and continuation scoped', () => {
  const source = wire.show.thread_id;
  const stream = 'fixture:assistant';
  const reply = { ...wire.timeline, type: 'thread_ledger.assistant.home.history.ok',
    source_thread_id: source, stream_id: stream };
  const page = readAssistantHistoryPage(reply, source, stream);
  assert.deepEqual(page.nextKey, wire.timeline.next_key);
  assert.ok(page.entries.some(row => row.sourceMissing));
  assert.throws(() => readAssistantHistoryPage(reply, 'other-source', stream), /Invalid/);
  assert.throws(() => readAssistantHistoryPage(reply, source, 'other-stream'), /Invalid/);
  assert.throws(() => readTimelinePage(reply), /Invalid/);
});

test('only a full current input exposes its media in the thread conversation', () => {
  const input = { ...wire.timeline.entries[1], subject_kind: 'operator_message', full_text: true, text: '',
    source_missing: false, attachments: [{key: 'a'.repeat(64), mime: 'image/png'}] };
  const page = { ...wire.timeline, entries: [input, ...wire.timeline.entries] };
  assert.deepEqual(readTimelinePage(page).entries[0].attachments, input.attachments);
  for (const patch of [{source_missing: true}, {full_text: false}, {subject_kind: 'publication'}]) {
    assert.equal(readTimelinePage({...page, entries: [{...input, ...patch}, ...wire.timeline.entries]}).entries[0].attachments, undefined);
  }
  const earlier = {...page, type: 'thread_ledger.assistant.home.history.ok',
    stream_id: 'fixture:assistant', source_thread_id: wire.show.thread_id};
  assert.equal(readAssistantHistoryPage(earlier, earlier.source_thread_id, earlier.stream_id).entries[0].attachments, undefined);
});

test('only the exact undelivered value on a full current input reaches its row', () => {
  const input = { ...wire.timeline.entries[1], delivery: 'not_delivered' };
  const page = patch => ({ ...wire.timeline, entries: [{ ...input, ...patch }, ...wire.timeline.entries.slice(2)] });
  const first = patch => readTimelinePage(page(patch)).entries[0];
  assert.equal(first({}).delivery, 'not_delivered');
  for (const delivery of [undefined, null, true, '', 'failed', 'delivered', 'failed_after_delivery', 'Not_delivered', ['not_delivered']])
    assert.equal(Object.hasOwn(first({ delivery }), 'delivery'), false, String(delivery));
  for (const patch of [{ source_missing: true }, { full_text: false }, { subject_kind: 'direct_message' },
    { subject_kind: 'publication', entry_kind: 'publication' }, { subject_kind: 'thread_event', entry_kind: 'thread_event' }])
    assert.equal(Object.hasOwn(first(patch), 'delivery'), false, JSON.stringify(patch));
});

test('lane groups preserve identity through equal titles, missing and unresolved inventory', () => {
  const row = (id, lane) => ({ ...wire.list.threads[0], thread_id: id, canonical_thread_id: id,
    filing: lane === undefined ? undefined : { home_lane: lane, color_key: 'gray', linked_lanes: ['elsewhere'] } });
  const reply = { ...wire.list, threads: [row('a', 'x'), row('b', null), row('c', 'y'), row('d', undefined), row('e', 'z')] };
  const inventory = { lanes: [{ lane_id: 'x', title: 'No lane' }, { lane_id: 'y', title: 'No lane' }] };
  const current = readThreadList(reply, { inventory, inventoryCurrent: true });
  assert.deepEqual(current.map(row => row.laneGroupKey), ['lane:x', 'none', 'lane:y', 'unknown', 'lane:z']);
  assert.deepEqual(current.map(row => row.lane), ['No lane', 'No lane', 'No lane', 'Lane unavailable', 'Lane unavailable']);
  const expired = readThreadList(reply, { inventory });
  assert.deepEqual(expired.map(row => row.laneGroupKey), current.map(row => row.laneGroupKey));
  assert.deepEqual(expired.map(row => row.lane), ['Lane unavailable', 'No lane', 'Lane unavailable', 'Lane unavailable', 'Lane unavailable']);
});

test('only a bounded valid progress line and strict waiting facts reach the list projection', () => {
  const fixture = require('../pentacle-chat-core/tests/fixtures/thread-list-preview-v1.json');
  const rows = readThreadList(fixture.list, { inventory: fixture.inventory, inventoryCurrent: true });
  assert.deepEqual(rows.map(row => row.waiting), [false, true, true, null, null, false]);
  assert.deepEqual(rows.map(row => row.preview), [
    'The scroll fix is in review.', 'Two dates are available. Pick one.', 'Review the Beat and Melody editor.', undefined, undefined, 'Boots and goggles are checked off.',
  ]);
  assert.deepEqual(rows.map(row => row.laneGroupKey), ['lane:lane-a', 'lane:lane-b', 'lane:lane-a', 'none', 'unknown', 'lane:lane-b']);
  assert.equal(rows[3].updatedAt, null);
  assert.equal(rows[3].lane, 'No lane');
  assert.equal(rows[4].lane, 'Lane unavailable');
});

test('a preview shows a full UTC time in the device zone and leaves a bare clock or an undated row as written', () => {
  const preview = (status_preview, last_visible_at = '2026-12-23T23:45:00Z') =>
    readThreadList({ ...wire.list, threads: [{ ...wire.list.threads[0], status_preview, last_visible_at }] })[0].preview;
  const full = "Tonight's build lands at 2026-12-24T04:00Z", saved = process.env.TZ;
  try {
    process.env.TZ = 'America/Chicago';
    assert.equal(preview(full), "Tonight's build lands at Wed, Dec 23, 10:00 PM CST");
    assert.equal(preview('Build lands at 04:00 UTC'), 'Build lands at 04:00 UTC');
    assert.equal(preview(full, null), full);
    process.env.TZ = 'Asia/Kolkata';
    assert.equal(preview(full), "Tonight's build lands at Thu, Dec 24, 9:30 AM GMT+5:30");
  } finally { if (saved === undefined) delete process.env.TZ; else process.env.TZ = saved; }
});

test('authorized list marks are distinct and independent of activity order, lane names and labels', () => {
  const source = require('../pentacle-chat-core/tests/fixtures/thread-list-preview-v1.json');
  const first = readThreadList(source.list, { inventory: source.inventory, inventoryCurrent: true });
  const second = readThreadList({ ...source.list, threads: source.list.threads.slice().reverse().map(row => ({ ...row, title: 'Renamed' })) });
  assert.equal(new Set(first.map(row => row.mark)).size, first.length);
  assert.ok(first.every(row => typeof row.mark === 'string' && row.mark.startsWith('M')));
  assert.deepEqual(new Map(second.map(row => [row.id, row.mark])), new Map(first.map(row => [row.id, row.mark])));
});

const { createFixtureReadAdapter } = require('../renderer/next/thread_read_session');

function exchangeReader(t, timeline) {
  const show = { ...wire.show, chat: wire.show.lead, append_protocol: 'composite_v2', append_target: null };
  const reader = createFixtureReadAdapter({ request: async payload => {
    if (payload.type === 'thread_ledger.thread.show') return show;
    const entries = await timeline(payload.after_key?.[1]);
    const last = entries.at(-1);
    return { ...wire.timeline, entries, next_key: last
      ? [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] : null };
  } });
  t.after(() => reader.destroy());
  return reader;
}

test('a Home correction below an unchanged first page withdraws the older exchange without a thread revision', async t => {
  const [recent, , input, answer] = wire.timeline.entries.slice(2);
  let linked = true;
  const reader = exchangeReader(t, after => !after ? [recent] : linked && after === recent.subject_id ? [input, answer] : []);
  await reader.select(wire.show.thread_id);
  await reader.loadOlder();
  const ids = () => reader.snapshot().history.map(row => row.subjectId);
  assert.deepEqual(ids(), ['1', '2', '4']);
  linked = false;
  await reader.refreshLatest({ refreshShow: true });
  assert.deepEqual(ids(), ['4']);
  await reader.loadOlder();
  assert.deepEqual(ids(), ['4']);
});

test('a late continuation cannot put a corrected Home input back after refresh', async t => {
  const [, , recent, , input] = wire.timeline.entries;
  let release;
  const reader = exchangeReader(t, after => {
    if (!after) return [recent];
    if (release) return [];
    return new Promise(resolve => { release = () => resolve([input]); });
  });
  await reader.select(wire.show.thread_id);
  const older = reader.loadOlder();
  await reader.refreshLatest({ refreshShow: true });
  release();
  await older;
  assert.deepEqual(reader.snapshot().history.map(row => row.subjectId), ['4']);
});

test('a registered conversation never reopens linked content from a cached page while offline', async t => {
  let offline = false;
  const reader = exchangeReader(t, () => {
    if (offline) throw new Error('offline');
    return wire.timeline.entries.slice(4);
  });
  await reader.select(wire.show.thread_id);
  assert.equal(reader.snapshot().history.length, 2);
  reader.deselect();
  offline = true;
  const reopening = reader.select(wire.show.thread_id);
  assert.deepEqual(reader.snapshot().history, []);
  await reopening;
  assert.deepEqual(reader.snapshot().history, []);
});

test('a failed reread of an older page withdraws the entire registered exchange until it is verified again', async t => {
  let failed = false;
  const reader = exchangeReader(t, after => {
    if (!after) return [wire.timeline.entries[4]];
    if (failed) throw new Error('unavailable');
    return after === '2' ? [wire.timeline.entries[5]] : [];
  });
  await reader.select(wire.show.thread_id);
  await reader.loadOlder();
  const ids = () => reader.snapshot().history.map(row => row.subjectId);
  assert.deepEqual(ids(), ['1', '2']);
  failed = true;
  await reader.refreshLatest({ refreshShow: true });
  assert.deepEqual(ids(), []);
  failed = false;
  await reader.refreshLatest({ refreshShow: true });
  assert.deepEqual(ids(), ['1', '2']);
});
