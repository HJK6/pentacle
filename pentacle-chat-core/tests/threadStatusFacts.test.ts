import { test } from 'node:test';
import assert from 'node:assert/strict';
import { decodeThreadList, decodeThreadShow } from '../src/services/threadTimeline';
import type { ThreadOverview } from '../src/services/threadTimeline';
import { threadListStatusFacts, threadDetailStatusFacts } from '../src/services/threadStatusFacts';

const identity = 'thread-a';
const stamp = '2026-12-22T20:56:09.123456Z';
const filing = { home_lane: null, color_key: 'gray' };
const base: ThreadOverview = {
  thread_id: identity, title: 'Thread', state: 'open', canonical_thread_id: identity, merged_into: null,
  filing,
};

function list(overrides: Partial<ThreadOverview> = {}) {
  const decoded = decodeThreadList({ type: 'thread_ledger.thread.list.ok', threads: [{ ...base, ...overrides }] });
  assert.ok(decoded);
  return decoded.threads[0];
}

function show(overrides: Record<string, unknown> = {}) {
  const decoded = decodeThreadShow({
    ...base, type: 'thread_ledger.thread.show.ok', revision: 'revision-a',
    waiting_for_operator: [], ...overrides,
  }, String(overrides.thread_id ?? identity));
  assert.ok(decoded);
  return decoded;
}

test('list facts use only physical identity, lifecycle, visible activity and the supplied attention bit', () => {
  const row = list({
    state: 'finished', canonical_thread_id: 'survivor', merged_into: 'survivor',
    last_visible_at: stamp, waiting: false,
    unread: 9, unanswered: true, working: true, failed_sends: 3, waiting_for_operator: ['q-other'],
  });
  assert.deepEqual(threadListStatusFacts(row), {
    threadId: identity, state: 'finished', lastVisibleAt: stamp, waiting: false,
  });
  assert.deepEqual(threadListStatusFacts(list({ state: 'parked', last_visible_at: null, waiting: true })), {
    threadId: identity, state: 'parked', lastVisibleAt: null, waiting: true,
  });
  assert.deepEqual(threadListStatusFacts(list({
    filing: undefined, updated_at: stamp, last_activity: stamp, waiting_for_operator: ['q-other'],
  })), {
    threadId: identity, state: 'open', lastVisibleAt: null, waiting: null,
  });
  assert.equal(threadListStatusFacts(list({ last_visible_at: 'invalid stamp' }))?.lastVisibleAt, null);
  assert.equal(threadListStatusFacts(null), null);
  assert.equal(threadListStatusFacts(undefined), null);
});

test('origin attention can precede linking, then linked IDs deduplicate, then answering clears only fresh source facts', () => {
  const before = list({ last_visible_at: stamp, waiting: true });
  const beforeDetail = show({ waiting_for_operator: [], waiting: false });
  assert.deepEqual(threadListStatusFacts(before), {
    threadId: identity, state: 'open', lastVisibleAt: stamp, waiting: true,
  });
  assert.deepEqual(threadDetailStatusFacts(before, beforeDetail, true), {
    threadId: identity, canonicalThreadId: identity, revision: 'revision-a', linkedOpenQuestionIds: [],
  });
  const linked = show({
    revision: 'revision-b', waiting_for_operator: ['q-one', 'q-two', 'q-one'],
    question_context: { 'q-answered': {}, 'q-one': {} },
    last_visible_at: '2026-12-22T20:00:00Z',
  });
  assert.deepEqual(threadDetailStatusFacts(before, linked, true), {
    threadId: identity, canonicalThreadId: identity, revision: 'revision-b', linkedOpenQuestionIds: ['q-one', 'q-two'],
  });
  assert.equal(threadListStatusFacts(before)?.lastVisibleAt, stamp);

  const answered = list({ waiting: false });
  assert.deepEqual(threadDetailStatusFacts(answered, show({ revision: 'revision-c' }), true), {
    threadId: identity, canonicalThreadId: identity, revision: 'revision-c', linkedOpenQuestionIds: [],
  });
  // Even an accepted contextual detail with links supplies no overview attention.
  assert.equal(threadListStatusFacts(answered)?.waiting, false);
  assert.equal(threadListStatusFacts(list())?.waiting, null);
  assert.equal(threadDetailStatusFacts(answered, linked, false), null);
  assert.equal(threadDetailStatusFacts(null, linked, true), null);
});

test('detail requires the exact current unmerged physical destination and an independently fresh show', () => {
  const row = list({ waiting: true });
  const detail = show({ waiting_for_operator: ['q-one'] });
  assert.ok(threadDetailStatusFacts(row, detail, true));
  assert.equal(threadDetailStatusFacts(row, detail, false), null);
  assert.equal(threadDetailStatusFacts(row, detail), null);
  assert.equal(threadDetailStatusFacts(row, null, true), null);
  assert.equal(threadDetailStatusFacts(row, show({ thread_id: 'thread-b', canonical_thread_id: 'thread-b' }), true), null);
  assert.equal(threadDetailStatusFacts(row, show({ thread_id: 'thread-b', canonical_thread_id: identity }), true), null);
  assert.equal(threadDetailStatusFacts(row, show({ canonical_thread_id: 'thread-b', merged_into: 'thread-b' }), true), null);
  assert.equal(threadDetailStatusFacts(list({ canonical_thread_id: 'thread-b', merged_into: 'thread-b' }), detail, true), null);
  assert.equal(threadDetailStatusFacts(
    list({ canonical_thread_id: 'thread-b', merged_into: 'thread-b' }),
    show({ canonical_thread_id: 'thread-b', merged_into: 'thread-b' }), true,
  ), null);
  assert.equal(threadDetailStatusFacts(row, show({ canonical_thread_id: 'thread-b' }), true), null);
  assert.equal(threadDetailStatusFacts(list({ canonical_thread_id: 'thread-b' }), detail, true), null);
  assert.equal(threadDetailStatusFacts(row, show({ merged_into: 'thread-b' }), true), null);
  assert.equal(threadDetailStatusFacts(list({ merged_into: 'thread-b' }), detail, true), null);
});

test('absent, redacted or malformed contextual fields yield no supplemental facts', () => {
  const row = list({ waiting: true });
  assert.equal(threadDetailStatusFacts(list({ filing: undefined }), show(), true), null);
  assert.equal(threadDetailStatusFacts(row, show({ filing: undefined }), true), null);
  for (const revision of [undefined, null, 5, {}, '', '   ']) {
    assert.equal(threadDetailStatusFacts(row, show({ revision }), true), null);
  }
  for (const waiting of [undefined, null, {}, 'q-one', [1], [''], ['  '], ['q-one', null], Array(1)]) {
    assert.equal(threadDetailStatusFacts(row, show({ waiting_for_operator: waiting }), true), null);
  }
  assert.equal(threadListStatusFacts(row)?.waiting, true);
  assert.ok(threadDetailStatusFacts(row, show(), true));
});
