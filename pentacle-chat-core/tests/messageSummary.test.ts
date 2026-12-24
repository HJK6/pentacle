import assert from 'node:assert/strict';
import test from 'node:test';
import {
  applyFetchedStreamEvents,
  applyPentacleEvent,
  applyPentacleMessageSummary,
  decodeMessageSummary,
  initialPentacleStreamState,
  selectSessionDetail,
  type PentacleEvent,
  type PentacleStreamState,
} from '../src/index.ts';

const ordinary = 'fixture:ordinary';
const composite = 'fixture:assistant';
const session = (stream: string, extra: Record<string, unknown> = {}) => ({
  stream_id: stream, host: 'fixture', provider: 'claude', session_name: stream.split(':')[1],
  last_event_at: '2026-12-23T12:00:00.000Z', last_text: '', last_kind: '', draft: '', pending: false,
  working: false, online: true, ...extra,
});
const words = 'First the long thing I said, then the rest of it in my own words.';
// An ordinary chat names a message by its request id, the assistant composite by its message id.
const event = (stream: string, extra: Partial<PentacleEvent> = {}): PentacleEvent => ({
  daemon_seq: 1, host: 'fixture', provider: 'claude', session_id: stream, session_name: stream.split(':')[1],
  stream_id: stream, timestamp: '2026-12-23T12:00:01.000Z', kind: 'USER', text: words,
  ...(stream === composite ? { message_id: 'optimistic_composite_1' } : { request_id: 'send-1' }), ...extra,
});
const idFor = (stream: string) => (stream === composite ? 'optimistic_composite_1' : 'send-1');
const summary = (revision: number, text = `point one\npoint two r${revision}`) => ({ text, revision });
const frame = (stream: string, value: unknown, message_id = idFor(stream)) =>
  ({ type: 'message.summary', stream_id: stream, message_id, summary: value });
const state = (stream: string, events = [event(stream)]): PentacleStreamState => ({
  ...initialPentacleStreamState,
  sessions: [session(ordinary), session(composite, { session_kind: 'assistant_composite' })],
  events,
});
const rows = (value: PentacleStreamState, stream: string) =>
  selectSessionDetail(value, stream, { visibleCount: 'all', emitRenderTelemetry: false })!
    .transcriptItems.filter(item => item.isUser);
const row = (value: PentacleStreamState, stream: string) => rows(value, stream)[0];

test('a message without a summary has no summary field', () => {
  assert.equal('summary' in row(state(ordinary), ordinary), false);
});

for (const stream of [ordinary, composite]) {
  test(`a pushed summary redraws the drawn bubble once, in ${stream}`, () => {
    const before = state(stream);
    const drawn = row(before, stream);
    const after = applyPentacleMessageSummary(before, frame(stream, summary(1)));
    const next = row(after, stream);
    assert.notEqual(next, drawn);
    assert.deepEqual(next.summary, summary(1));
    assert.equal(next.text, words, 'his words stay the message text');
    assert.equal(rows(after, stream).length, 1);
    assert.equal(after.events, before.events, 'the frame never enters the transcript');
  });

  test(`a history read attaches its summary to the drawn bubble, in ${stream}`, () => {
    const before = state(stream);
    const drawn = row(before, stream);
    const after = applyFetchedStreamEvents(before, [event(stream, { summary: summary(1) })]);
    assert.notEqual(row(after, stream), drawn);
    assert.deepEqual(row(after, stream).summary, summary(1));
    assert.equal(rows(after, stream).length, 1);
  });
}

test('a push and a read of one summary attach it once', () => {
  let current = applyPentacleMessageSummary(state(ordinary), frame(ordinary, summary(1)));
  const drawn = row(current, ordinary);
  current = applyFetchedStreamEvents(current, [event(ordinary, { summary: summary(1) })]);
  assert.equal(rows(current, ordinary).length, 1);
  assert.equal(row(current, ordinary), drawn);
});

test('the higher revision wins whichever of read and push arrives first', () => {
  let pushedFirst = applyPentacleMessageSummary(state(ordinary), frame(ordinary, summary(2)));
  pushedFirst = applyFetchedStreamEvents(pushedFirst, [event(ordinary, { summary: summary(1) })]);
  assert.deepEqual(row(pushedFirst, ordinary).summary, summary(2));

  let readFirst = applyFetchedStreamEvents(state(ordinary), [event(ordinary, { summary: summary(2) })]);
  readFirst = applyPentacleMessageSummary(readFirst, frame(ordinary, summary(1)));
  assert.deepEqual(row(readFirst, ordinary).summary, summary(2));
  readFirst = applyPentacleMessageSummary(readFirst, frame(ordinary, summary(3)));
  assert.deepEqual(row(readFirst, ordinary).summary, summary(3));

  const repeated = applyPentacleMessageSummary(readFirst, frame(ordinary, summary(3)));
  assert.equal(repeated, readFirst);
});

test('a summary that arrives before its message attaches when the message does', () => {
  let current = applyPentacleMessageSummary(state(ordinary, []), frame(ordinary, summary(1)));
  current = applyPentacleEvent(current, event(ordinary));
  assert.deepEqual(row(current, ordinary).summary, summary(1));
});

test('frames for another message, another stream or with a bad body change nothing', () => {
  const before = state(ordinary);
  assert.equal(row(applyPentacleMessageSummary(before, frame(ordinary, summary(1), 'send-2')), ordinary).summary, undefined);
  assert.equal(row(applyPentacleMessageSummary(before, frame(composite, summary(1), 'send-1')), ordinary).summary, undefined);
  for (const bad of [null, {}, { text: '', revision: 1 }, { text: ' \n ', revision: 1 }, { text: 'x', revision: 0 },
    { text: 'x', revision: 1.5 }, { text: 'x', revision: '1' }, { text: 7, revision: 1 }]) {
    assert.equal(applyPentacleMessageSummary(before, frame(ordinary, bad)), before, JSON.stringify(bad));
    assert.equal(decodeMessageSummary(bad), undefined);
  }
  assert.equal(applyPentacleMessageSummary(before, { type: 'message.summary', summary: summary(1) }), before);
});

test('only his own messages take a summary', () => {
  const reply = event(ordinary, { daemon_seq: 2, kind: 'ASSIST', text: 'An answer', summary: summary(1) });
  const current = state(ordinary, [event(ordinary), reply]);
  const items = selectSessionDetail(current, ordinary, { visibleCount: 'all', emitRenderTelemetry: false })!.transcriptItems;
  assert.ok(items.every(item => item.summary === undefined));
});

test('each kind of chat looks up only its own identifier', () => {
  for (const [stream, own, other] of [[ordinary, 'request-own', 'message-other'], [composite, 'message-own', 'request-other']]) {
    const [message_id, request_id] = stream === composite ? [own, other] : [other, own];
    let current = state(stream, [event(stream, { message_id, request_id })]);
    current = applyPentacleMessageSummary(current, frame(stream, summary(5), other));
    assert.equal(row(current, stream).summary, undefined, `${stream} must not read ${other}`);
    current = applyPentacleMessageSummary(current, frame(stream, summary(1), own));
    assert.deepEqual(row(current, stream).summary, summary(1));
  }
});
