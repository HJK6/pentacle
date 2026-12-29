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

test('two confirmed deliveries retain both answer parents across refresh and reconnect', () => {
  const sent = (ids: string[]) => tag(user, { direction: 'for', thread_ids: [a, b], sent_thread_ids: ids });
  const replies = [a, b].map((id, i) => tag({ ...answer, message_id: 'reply-' + i, daemon_seq: 11 + i },
    { direction: 'from', thread_id: id, handover: true, parent }));
  const page = [sent([a, b]), ...replies];
  const partial = core.replaceThreadOrigins(history(page), stream, [sent([a]), replies[0]]);
  assert.deepEqual(rows(partial)[0].threadOrigin, { direction: 'for', threadIds: [a, b], sentThreadIds: [a] });
  const both = core.replaceThreadOrigins(partial, stream, page);
  assert.notEqual(rows(both)[0].threadOrigin, rows(partial)[0].threadOrigin);
  const refreshed = core.replaceThreadOrigins(both, stream, [sent([a, b])]);
  for (const state of [refreshed, core.replaceThreadOrigins(history(page), stream, page)]) {
    assert.deepEqual(rows(state).map(row => row.threadOrigin), [
      { direction: 'for', threadIds: [a, b], sentThreadIds: [a, b] },
      ...[a, b].map(threadId => ({ direction: 'from', threadId, handover: true,
        parent: { streamId: stream, messageId: 'one', daemonSeq: 10, preview: user.text } })),
    ]);
  }
  const revoked = rows(core.replaceThreadOrigins(both, stream, null, { threadId: a }));
  assert.deepEqual(revoked[0].threadOrigin, { direction: 'for', threadIds: [b], sentThreadIds: [b] });
  assert.equal(revoked[1].threadOrigin, undefined);
  assert.deepEqual(revoked[2].threadOrigin, rows(both)[2].threadOrigin);
});

test('an absent handover preview leaves an exact link, malformed previews and wrong IDs never do', () => {
  const source = { stream_id: stream, message_id: 'one', daemon_seq: 10 };
  const from = { ...label, handover: true };
  const decode = (value: unknown) => core.decodeThreadOrigin(tag(answer, { ...from, parent: value }));
  assert.deepEqual(decode(source), { direction: 'from', threadId: a, handover: true,
    parent: { streamId: stream, messageId: 'one', daemonSeq: 10 } });
  for (const delta of [{ stream_id: 'other' }, { message_id: 'other' }, { daemon_seq: 11 },
    { preview: null }, { preview: '' }, { preview: 3 }, { preview: 'line\nbreak' }, { preview: 'x'.repeat(161) }]) {
    assert.deepEqual(decode({ ...source, ...delta }), { direction: 'from', threadId: a, handover: true });
  }
  assert.deepEqual(core.decodeThreadOrigin(tag(answer, { ...label, parent: source })),
    { direction: 'from', threadId: a });
});

test('only distinct authorized sent destinations are accepted, preserving wire order', () => {
  const c = 'thr-' + 'c'.repeat(32);
  const decode = (sent: unknown) => core.decodeThreadOrigin(tag(user,
    { direction: 'for', thread_ids: [a, b, c], sent_thread_ids: sent }));
  const prior = { direction: 'for', threadIds: [a, b, c] };
  for (const sent of [[b, a], [a], []]) assert.deepEqual(decode(sent), { ...prior, sentThreadIds: sent });
  for (const value of [null, a, ['unknown'], [a, a], [a, b, c], ['thr-' + 'd'.repeat(32)]])
    assert.deepEqual(decode(value), prior);
});

test('an older service keeps its singleton quote rule and never invents deliveries', () => {
  const oldPage = [tag(user, { direction: 'for', thread_ids: [a, b] }), single[1]];
  const state = core.replaceThreadOrigins(history(oldPage), stream, oldPage);
  assert.deepEqual(rows(state).map(row => row.threadOrigin),
    [{ direction: 'for', threadIds: [a, b] }, { direction: 'from', threadId: a }]);
});

test('a missing landing or a loaded parent with the wrong identity removes the quote', () => {
  const reply = tag(answer, { ...label, handover: true, parent });
  for (const input of [tag(user, { direction: 'for', thread_ids: [a, b], sent_thread_ids: [b] }),
    tag({ ...user, message_id: 'different' }, { direction: 'for', thread_ids: [a, b], sent_thread_ids: [a] })]) {
    const page = [input, reply];
    const state = core.replaceThreadOrigins(history(page), stream, page);
    assert.deepEqual(rows(state)[1].threadOrigin, { direction: 'from', threadId: a, handover: true });
  }
});

// The input is filed after its direct echo, before the first answer.
const ownEcho = { ...user, raw: { assistant_composite: true }, optimistic_id: 'one' };
function sentInput(echo: PentacleEvent = ownEcho) {
  const sent = core.sendOptimisticMessage(seed, { streamId: stream, text: user.text, optimisticId: 'one',
    requestId: 'send-one', createdAt: Date.parse(user.timestamp) });
  return core.reconcileOptimisticSendWithServerEvent(sent, 'one', echo);
}

test('filing a directly confirmed input updates the same bubble before any answer and on reopening', () => {
  const held = sentInput();
  const page = [{ ...single[0], optimistic_id: 'one' }];
  const filed = core.replaceThreadOrigins(held, stream, page);
  const reopened = core.applyFetchedStreamEvents(held, page, { requestedStreamId: stream });
  for (const state of [filed, core.replaceThreadOrigins(reopened, stream, page),
    core.replaceThreadOrigins(history(page), stream, page)]) {
    assert.deepEqual(rows(state).map(item => [item.messageId, item.daemonSeq, item.threadOrigin]),
      [['one', 10, { direction: 'for', threadIds: [a] }]]);
  }
  const replay = core.applyPentacleEvent(filed, ownEcho);
  assert.deepEqual(rows(replay).map(item => item.threadOrigin), [{ direction: 'for', threadIds: [a] }]);
  assert.equal(rows(filed)[0].id, rows(held)[0].id);
  assert.equal(rows(filed)[0].eventKey, stream + ':10');
  assert.equal(core.replaceThreadOrigins(filed, stream, page), filed);
  assert.equal(rows(core.replaceThreadOrigins(filed, stream, [ownEcho]))[0].threadOrigin, undefined);
});

test('an older confirmed input keeps both associations, only confirmed quotes, and loses revoked proof', () => {
  const replies = [a, b].map((id, i) => tag({ ...answer, message_id: 'reply-' + i, daemon_seq: 11 + i },
    { direction: 'from', thread_id: id, handover: true, parent }));
  const held = core.applyFetchedStreamEvents(sentInput(), replies, { requestedStreamId: stream });
  for (const sent of [[], [a], [a, b]]) {
    const input = tag(ownEcho, { direction: 'for', thread_ids: [a, b], sent_thread_ids: sent });
    const updated = core.replaceThreadOrigins(held, stream, [input, ...replies]);
    const items = rows(updated);
    assert.deepEqual(items[0].threadOrigin, { direction: 'for', threadIds: [a, b], sentThreadIds: sent });
    assert.deepEqual(items.slice(1).map(({threadOrigin: o}) => o?.direction === 'from' && o.parent?.daemonSeq),
      [a, b].map(id => sent.includes(id) ? 10 : undefined));
    const revoked = core.replaceThreadOrigins(updated, stream, null, { threadId: a });
    assert.deepEqual(rows(revoked)[0].threadOrigin,
      { direction: 'for', threadIds: [b], sentThreadIds: sent.filter(id => id === b) });
    const removed = core.replaceThreadOrigins(updated, stream, null, { sequences: new Set([10]) });
    assert.equal(rows(removed)[0].threadOrigin, undefined);
    assert.ok(rows(removed).slice(1).every(({threadOrigin: o}) => o?.direction === 'from' && !o.parent));
  }
});

test('neither local rows, fallback receipt carryover nor mismatched input evidence grants a label', () => {
  const held = sentInput();
  for (const difference of [{ stream_id: 'other' }, { message_id: 'other' }, { daemon_seq: 20 },
    { kind: 'ASSIST_TEXT' as const }, { client_origin: true }]) {
    const other = { ...single[0], ...difference };
    assert.equal(core.replaceThreadOrigins(held, stream, [other]), held);
  }
  const replay = core.applyPentacleEvent(held, { ...ownEcho, optimistic_id: undefined });
  assert.equal(replay.events[0].receiptDirectMatch, true);
  for (const event of [replay.events[0], JSON.parse(JSON.stringify(held.events[0])),
    sentInput({ ...ownEcho, message_id: 'other' }).events[0],
    sentInput({ ...ownEcho, optimistic_id: undefined }).events[0],
    sentInput({ ...ownEcho, client_origin: true }).events[0],
    ...[0, -1, 1.5, NaN, 2 ** 53].map(daemon_seq => sentInput({ ...ownEcho, daemon_seq }).events[0])]) {
    assert.equal(core.threadOriginSequence(event), undefined);
    const local = { ...held, events: [event] };
    assert.equal(core.replaceThreadOrigins(local, stream, single), local);
  }
});
