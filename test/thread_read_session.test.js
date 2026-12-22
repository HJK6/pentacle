'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createFixtureReadAdapter } = require('../renderer/next/thread_read_session');
const flush = () => new Promise(resolve => setImmediate(resolve));
const list = threads => ({ type: 'thread_ledger.thread.list.ok', threads });
const row = { thread_id: 'a', title: 'Thread A', state: 'open', canonical_thread_id: 'a', merged_into: null };
const event = { subject_kind: 'direct_reply', subject_stream: 'fixture:lead', subject_id: '1',
  entry_kind: 'direct_reply', happened_at: '2026-01-01T00:00:00Z', author: 'fixture',
  opening_words: 'Synthetic answer', detail: '', source_missing: false, pointer: {},
  full_text: true, text: 'Synthetic answer' };
const page = { type: 'thread_ledger.timeline.ok', paused: false, reached: {}, text: '', entries: [event],
  next_key: [event.happened_at, event.subject_id, event.subject_kind, event.subject_stream] };

for (const scenario of ['removed', 'merged']) {
  test(`list refresh ${scenario} invalidates a selected thread and discards its late page`, async () => {
    let current = [row], completePage;
    const requests = [];
    const adapter = createFixtureReadAdapter({ request: async payload => {
      requests.push(payload);
      if (payload.type === 'thread_ledger.thread.list') return list(current);
      if (payload.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...row };
      if (payload.type === 'thread_ledger.timeline') return new Promise(resolve => { completePage = resolve; });
      throw new Error('Unexpected fixture request');
    } });
    await adapter.loadList();
    const pending = adapter.select('a'); await flush();
    assert.equal(typeof completePage, 'function', 'timeline request was actually started');
    current = scenario === 'removed' ? [] : [{ ...row, canonical_thread_id: 'b', merged_into: 'b' }];
    await adapter.loadList();
    const invalid = adapter.snapshot();
    assert.equal(invalid.selected, null); assert.equal(invalid.context, null);
    assert.deepEqual(invalid.history, []); assert.equal(invalid.error, 'Thread unavailable');
    completePage(page); await pending;
    const after = adapter.snapshot();
    assert.equal(after.selected, null); assert.deepEqual(after.history, []); assert.equal(after.nextKey, null);
    assert.equal(requests.some(request => request.thread_id === 'b' || request.thread === 'b'), false);
  });
}

test('unchanged selected thread accepts its own late page after a valid list refresh', async () => {
  let completePage;
  const adapter = createFixtureReadAdapter({ request: async payload => {
    if (payload.type === 'thread_ledger.thread.list') return list([row]);
    if (payload.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...row };
    if (payload.type === 'thread_ledger.timeline') return new Promise(resolve => { completePage = resolve; });
    throw new Error('Unexpected fixture request');
  } });
  await adapter.loadList(); const pending = adapter.select('a'); await flush();
  await adapter.loadList();
  assert.equal(adapter.snapshot().selected, 'a');
  completePage(page); await pending;
  assert.equal(adapter.snapshot().selected, 'a');
  assert.equal(adapter.snapshot().history[0].text, 'Synthetic answer');
  assert.deepEqual(adapter.snapshot().nextKey, page.next_key);
});

test('a failed list refresh clears the selected data instead of retaining stale authorization', async () => {
  let unavailable = false;
  const adapter = createFixtureReadAdapter({ request: async payload => {
    if (payload.type === 'thread_ledger.thread.list') {
      if (unavailable) throw new Error('unavailable');
      return list([row]);
    }
    if (payload.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...row };
    if (payload.type === 'thread_ledger.timeline') return page;
    throw new Error('Unexpected fixture request');
  } });
  await adapter.loadList(); await adapter.select('a'); unavailable = true; await adapter.loadList();
  assert.equal(adapter.snapshot().selected, null); assert.equal(adapter.snapshot().context, null);
  assert.deepEqual(adapter.snapshot().history, []); assert.equal(adapter.snapshot().error, 'List unavailable');
});


test('minimal unregistered show keeps original selection unavailable without loading history or redirecting', async () => {
  const requests = [];
  const adapter = createFixtureReadAdapter({ request: async payload => {
    requests.push(payload);
    if (payload.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', thread_id: 'a', state: 'unregistered' };
    throw new Error('Unexpected request');
  } });
  await adapter.select('a');
  const state = adapter.snapshot();
  assert.equal(state.selected, 'a'); assert.equal(state.context, null);
  assert.deepEqual(state.history, []); assert.equal(state.nextKey, null);
  assert.equal(state.error, 'Thread unavailable');
  assert.deepEqual(requests.map(request => request.type), ['thread_ledger.thread.show']);
});

test('refresh adds a correlated answer without losing the earlier source cursor', async () => {
  let current = page;
  const adapter = createFixtureReadAdapter({ request: async payload => {
    if (payload.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...row };
    if (payload.type === 'thread_ledger.timeline') return current;
    throw new Error('unexpected');
  } });
  await adapter.select('a'); const cursor = adapter.snapshot().nextKey;
  const answer = { ...event, subject_id: '2', request_id: 'request-2', text: 'Correlated reply' };
  current = { ...page, entries: [answer, event], next_key: page.next_key };
  await adapter.refreshLatest();
  const result = adapter.snapshot();
  assert.deepEqual(result.nextKey, cursor);
  assert.equal(result.history.find(item => item.text === 'Correlated reply').requestId, 'request-2');
  assert.equal(result.history.length, 2);
});

test('open_attention refresh revalidates a filtered selection by ID without losing history', async () => {
  let visible = true, allowed = true;
  const adapter = createFixtureReadAdapter({ request: async payload => {
    if (payload.type === 'thread_ledger.thread.list') {
      assert.equal(payload.view, 'open_attention');
      return { ...list(visible ? [row] : []), view: payload.view };
    }
    if (payload.type === 'thread_ledger.thread.show' && allowed) {
      return { type: 'thread_ledger.thread.show.ok', ...row, state: visible ? 'open' : 'finished' };
    }
    if (payload.type === 'thread_ledger.timeline') return page;
    throw new Error('Revoked');
  } });
  await adapter.loadList();
  assert.equal(adapter.snapshot().list.length, 1);
  await adapter.select('a');
  visible = false;
  await adapter.loadList();
  const state = adapter.snapshot();
  assert.deepEqual(state.list, []);
  assert.equal(state.selected, 'a');
  assert.equal(state.context.threadState, 'finished');
  assert.equal(state.history.length, 1);
  allowed = false;
  await adapter.loadList();
  assert.equal(adapter.snapshot().selected, null);
  assert.deepEqual(adapter.snapshot().history, []);
});
