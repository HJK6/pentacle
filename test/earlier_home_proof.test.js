'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { createThreadRpc } = require('../server/thread_rpc');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

const key = row => [row.happened_at, row.subject_id, row.subject_kind, row.subject_stream];
const rows = count => Array.from({ length: count }, (_, index) => ({
  ...wire.timeline.entries[0], subject_id: 'post-' + (count - index),
  happened_at: new Date(Date.UTC(2026, 0, 1, 0, 0, count - index)).toISOString(),
  full_text: true, text: 'Message ' + (count - index),
}));
function page(entries, more) {
  return { ...wire.timeline, entries, next_key: entries.length ? key(entries.at(-1)) : null,
    ...(more !== undefined && { has_more: more }) };
}

for (const result of ['explicit', 'older', 'empty', 'other source']) {
  test('earlier Home preserves the anchor and checks its own source when ' + result, async () => {
    const [anchor, older] = rows(2);
    const calls = [];
    const id = wire.show.thread_id, stream = 'fixture:home';
    const rpc = createThreadRpc({ authority: { isCurrent: () => true }, client: {
      async sendCommand(frame) {
        calls.push(frame);
        const probe = !!frame.after_key;
        return { ...page(probe ? result === 'empty' ? [] : [older] : [anchor],
          result === 'explicit' ? false : undefined),
          type: 'thread_ledger.assistant.home.history.ok', stream_id: stream,
          source_thread_id: probe && result === 'other source' ? 'elsewhere' : id };
      },
    } });
    const reply = await rpc.homeHistory({ sender: {} }, 'a'.repeat(64), id, null, key(anchor));
    assert.deepEqual(reply.next_key, key(anchor));
    assert.deepEqual(reply.entries, [anchor]);
    assert.equal(reply.has_more, result === 'older');
    assert.equal(calls.length, result === 'explicit' ? 1 : 2);
    if (calls.length === 2) {
      assert.deepEqual(calls[1].after_key, key(anchor));
      assert.equal(calls[1].thread_id, id);
      assert.equal(calls[1].limit, 1);
      assert.equal(calls[1].anchor_key, undefined);
    }
  });
}
