import assert from 'node:assert/strict';
import test from 'node:test';
import * as core from '../src/index.ts';
import type { PentacleEvent, PentacleStreamState } from '../src/index.ts';

const stream = 'fixture:assistant';
const a = 'thr-' + 'a'.repeat(32), b = 'thr-' + 'b'.repeat(32);
const user: PentacleEvent = {
  daemon_seq: 10, host: 'fixture', provider: 'composite', session_id: stream, session_name: 'assistant',
  stream_id: stream, timestamp: '2026-12-23T05:41:00.000Z', kind: 'USER', message_id: 'one', text: 'First request',
};
const answer: PentacleEvent = { ...user, daemon_seq: 11, kind: 'ASSIST_TEXT', text: 'Reply',
  message_id: 'publication:one', reply_to_message_id: 'one', publish_kind: 'prose' };
const seed: PentacleStreamState = {
  ...core.initialPentacleStreamState,
  sessions: [{ stream_id: stream, host: 'fixture', provider: 'composite', session_name: 'assistant',
    session_kind: 'assistant_composite', last_event_at: user.timestamp, last_text: '', last_kind: '', draft: '',
    pending: false, working: false, online: true }],
};
const parent = { stream_id: stream, message_id: 'one', daemon_seq: 10, preview: user.text };
const label = { direction: 'from', thread_id: a };
const tag = (event: PentacleEvent, origin?: unknown): PentacleEvent =>
  ({ ...event, raw: { assistant_composite: true, thread_origin: origin } });
const single = [tag(user, { direction: 'for', thread_ids: [a], thread_id: a }), tag(answer, { ...label, parent })];
const rows = (state: PentacleStreamState) => core.selectSessionDetail(state, stream,
  { visibleCount: 'all', emitRenderTelemetry: false })!.transcriptItems;
const history = (page = single) => core.applyFetchedStreamEvents(seed, page, { requestedStreamId: stream });

test('only an accepted page enables labels and the quote of its exact parent', () => {
  const plain = history();
  assert.ok(rows(plain).every(row => !row.threadOrigin));
  const state = core.replaceThreadOrigins(plain, stream, single);
  assert.deepEqual(rows(state).map(row => row.threadOrigin), [
    { direction: 'for', threadIds: [a] },
    { direction: 'from', threadId: a, parent: { streamId: stream, messageId: 'one', daemonSeq: 10, preview: user.text } },
  ]);
  assert.equal(core.replaceThreadOrigins(state, stream, single), state);
  const onlyAnswer = core.replaceThreadOrigins(history([answer]), stream, [single[1]]);
  assert.deepEqual(rows(onlyAnswer)[0].threadOrigin, rows(state)[1].threadOrigin);
});

test('refresh changes only exact events, including loaded older rows, and omission clears them', () => {
  const state = core.replaceThreadOrigins(history(), stream, single);
  for (const difference of [{ message_id: 'other' }, { daemon_seq: 9 }, { stream_id: 'other' }, { kind: 'SYSTEM' as const }]) {
    assert.equal(core.replaceThreadOrigins(state, stream, [{ ...user, ...difference }]), state);
  }
  const next = core.replaceThreadOrigins(state, stream, [tag(user, { direction: 'for', thread_ids: [b, a] })]);
  const listed = rows(next);
  assert.deepEqual(listed[0].threadOrigin, { direction: 'for', threadIds: [b, a] });
  assert.deepEqual(listed[1].threadOrigin, { direction: 'from', threadId: a });
  const cleared = core.replaceThreadOrigins(next, stream, [user]);
  assert.equal(rows(cleared)[0].threadOrigin, undefined);
  assert.deepEqual(rows(cleared)[1].threadOrigin, { direction: 'from', threadId: a });
  assert.ok(rows(core.replaceThreadOrigins(cleared, stream, null)).every(row => !row.threadOrigin));
});

test('legacy and many retain order and reject ambiguous or forged evidence', () => {
  const decode = (origin: unknown) => core.decodeThreadOrigin(tag(user, origin));
  assert.deepEqual(decode({ direction: 'for', thread_id: b }), { direction: 'for', threadIds: [b] });
  const ids = Array.from('abcdefgh', letter => 'thr-' + letter.charCodeAt(0).toString(16).repeat(16));
  assert.deepEqual(decode({ direction: 'for', thread_ids: ids }), { direction: 'for', threadIds: ids });
  for (const invalid of [label, { direction: 'for', thread_ids: [a, a] }, { direction: 'for', thread_ids: [b], thread_id: a },
    { direction: 'for', thread_ids: [] }, { direction: 'for', thread_ids: ['unknown'] }]) assert.equal(decode(invalid), undefined);
  assert.equal(core.decodeThreadOrigin({ ...single[0], client_origin: true }), undefined);
});

test('an invalid quote never loses the authorized standalone answer label', () => {
  for (const delta of [{ stream_id: 'other' }, { message_id: 'other' }, { daemon_seq: 11 },
    { preview: 'x'.repeat(161) }, { preview: 'two\nlines' }]) {
    assert.deepEqual(core.decodeThreadOrigin(tag(answer, { ...label, parent: { ...parent, ...delta } })),
      { direction: 'from', threadId: a });
  }
  assert.deepEqual(core.decodeThreadOrigin({ ...single[1], reply_to_message_ids: ['one', 'two'] }),
    { direction: 'from', threadId: a });
});

test('accepted evidence is transient and does not change the message or persist a raw quote', () => {
  const state = core.replaceThreadOrigins(history(), stream, single);
  assert.ok(state.events.every(event => !event.raw?.thread_origin));
  assert.deepEqual(state.events.map(event => event.text), [user.text, answer.text]);
  assert.equal(JSON.stringify(state.events).includes('preview'), false);
  const ordinary: PentacleStreamState = { ...seed, sessions: seed.sessions.map(({ session_kind, ...rest }) => rest) };
  const normal = core.applyFetchedStreamEvents(ordinary, single, { requestedStreamId: stream });
  assert.equal(core.replaceThreadOrigins(normal, stream, single), normal);
});
