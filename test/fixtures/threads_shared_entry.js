'use strict';

// Offline-only synthetic data. Bundle this entry for the isolated fixture;
// it never installs a bridge or contacts the daemon.
const { mountSharedThreadsFixture } = require('./threads_shared_fixture');
const transcriptView = require('../../renderer/src/shared_transcript_view.ts');
const row = (kind, id, timestamp, text) => ({
  subject_kind: kind, subject_stream: 'fixture:lead', subject_id: id,
  entry_kind: kind, happened_at: timestamp, author: 'fixture', opening_words: text,
  detail: '', source_missing: false, pointer: {}, full_text: true, text,
});
const histories = {
  'fixture-one': [
    row('direct_reply', '2', '2026-01-02T12:01:00Z', 'The list is ready.'),
    row('direct_message', 'request-one', '2026-01-02T12:00:00Z', 'How is the plan going?'),
    row('direct_reply', '1', '2026-01-01T12:00:00Z', 'Earlier context.'),
  ],
  'fixture-two': [row('direct_reply', '3', '2026-01-03T12:00:00Z', 'Two options to compare.')],
};
const key = item => [item.happened_at, item.subject_id, item.subject_kind, item.subject_stream];
async function readPage({ threadId, afterKey }) {
  const entries = histories[threadId] || [];
  const found = afterKey ? entries.findIndex(item => JSON.stringify(key(item)) === JSON.stringify(afterKey)) : -1;
  if (afterKey && found < 0) throw new Error('Unknown fixture cursor');
  const index = afterKey ? found + 1 : 0;
  const page = entries.slice(index, index + 2);
  return { type: 'thread_ledger.timeline.ok', entries: page,
    next_key: page.length ? key(page.at(-1)) : null, paused: false, reached: {}, text: '' };
}
mountSharedThreadsFixture(document.getElementById('threads'), { transcriptView, readPage, threads: [
  { id: 'fixture-one', title: 'Garden planning', lane: 'Home', hue: 'violet', state: 'working' },
  { id: 'fixture-two', title: 'Trip notes', lane: 'Travel', hue: 'orange', state: 'ask' },
] });
