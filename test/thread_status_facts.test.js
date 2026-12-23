'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const { readThreadContext, readThreadList } = require('../renderer/next/threads_read_model');

test('overview attention and contextual linked questions keep independent proofs', () => {
  const currentListRow = { ...wire.list.threads[0], waiting: true };
  const list = { ...wire.list, threads: [currentListRow] };
  assert.deepEqual(readThreadList(list)[0].listFacts, {
    threadId: currentListRow.thread_id, state: 'open', lastVisibleAt: currentListRow.last_visible_at, waiting: true,
  });
  const show = { ...wire.show, waiting_for_operator: [] };
  const context = readThreadContext(show, show.thread_id, { currentListRow, factsFresh: true });
  assert.deepEqual(context.detailFacts, {
    threadId: show.thread_id, canonicalThreadId: show.thread_id, revision: show.revision, linkedOpenQuestionIds: [],
  });
  assert.equal(context.appendTarget, null);
  assert.equal(readThreadList(list)[0].waiting, true);
  const linked = readThreadContext({ ...show, waiting_for_operator: ['q-one', 'q-one', 'q-two'] },
    show.thread_id, { currentListRow: { ...currentListRow, waiting: false }, factsFresh: true });
  assert.deepEqual(linked.detailFacts.linkedOpenQuestionIds, ['q-one', 'q-two']);
  assert.equal(readThreadList({ ...list, threads: [{ ...currentListRow, waiting: false }] })[0].waiting, false);
});

test('detail facts require a fresh authorized matching list row and well-formed show', () => {
  const currentListRow = wire.list.threads[0];
  const show = { ...wire.show, waiting_for_operator: ['q-one'] };
  for (const [patch, row, fresh] of [
    [{}, null, true], [{}, currentListRow, false], [{}, { ...currentListRow, filing: undefined }, true],
    [{ filing: undefined }, currentListRow, true], [{ canonical_thread_id: 'other' }, currentListRow, true],
    [{ revision: null }, currentListRow, true], [{ waiting_for_operator: ['q-one', null] }, currentListRow, true],
  ]) {
    assert.equal(readThreadContext({ ...show, ...patch }, show.thread_id, { currentListRow: row, factsFresh: fresh }).detailFacts, null);
  }
  assert.equal(readThreadContext(show, show.thread_id, { fresh: true, currentListRow }).detailFacts, null);
});
