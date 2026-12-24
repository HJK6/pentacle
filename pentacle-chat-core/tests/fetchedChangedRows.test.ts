import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import {
  applyFetchedStreamEvents,
  initialPentacleStreamState,
  reconcileOptimisticSendWithServerEvent,
  replaceThreadOrigins,
  selectSessionDetail,
  sendOptimisticMessage,
  type ChatAttachment,
  type PentacleEvent,
  type PentacleSessionSummary,
  type PentacleStreamState,
} from '../src/index.ts';

// A page of history replaces a held row only when it says something else, and it
// changes the state only when a row changed, came in or went out.

const STREAM_ID = 'fixture:chat';
const FULL = 1200;
const START = Date.UTC(2026, 11, 24);

function row(daemon_seq: number, overrides: Partial<PentacleEvent> = {}): PentacleEvent {
  return {
    daemon_seq, host: 'fixture', provider: 'claude', session_id: STREAM_ID, session_name: 'chat', stream_id: STREAM_ID,
    timestamp: new Date(START + daemon_seq * 1000).toISOString(), kind: 'USER', message_id: `m-${daemon_seq}`,
    text: `Row ${daemon_seq}`, raw: { source: 'jsonl', input_provenance: { kind: 'operator', verified: true } }, ...overrides,
  };
}
const rows = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, index) => row(from + index));
function open(events: PentacleEvent[]): PentacleStreamState {
  const session = { stream_id: STREAM_ID, host: 'fixture', provider: 'claude', session_name: 'chat', online: true } as PentacleSessionSummary;
  return applyFetchedStreamEvents({ ...initialPentacleStreamState, sessions: [session] }, events);
}
const held = (state: PentacleStreamState, seq: number) =>
  state.events.find((event) => Number(event.correlatedDaemonSeq ?? event.daemon_seq) === seq)!;
// As it comes over the wire: new objects, keys in another order.
const wire = (events: PentacleEvent[]) => events.map((event) => JSON.parse(JSON.stringify(
  Object.fromEntries(Object.entries({ ...event, raw: Object.fromEntries(Object.entries(event.raw ?? {}).reverse()) }).reverse()),
)) as PentacleEvent);

// The Web uses the plain read, the phone all three.
const modes = {
  fetch: {},
  live: { mode: 'live' },
  'current-tail': { mode: 'current-tail', requestedStreamId: STREAM_ID },
} as const;

for (const [mode, options] of Object.entries(modes)) {
  for (const [what, more] of [['alone', []], ['together with a new row', [row(4)]]] as const) {
    test(`a held row that reads differently is taken over, ${what}, ${mode}`, () => {
      const before = open(rows(1, 3));
      const changed = row(2, { kind: 'TELL', raw: { sender: 'fixture:peer', peer_payload: 'Row 2' } });
      const after = applyFetchedStreamEvents(before, [...wire([row(1)]), changed, ...wire([row(3)]), ...more], options);
      assert.deepEqual([held(after, 2).kind, held(after, 2).raw?.sender], ['TELL', 'fixture:peer']);
      assert.equal(after.events.length, 3 + more.length);
      assert.notEqual(after.eventContentVersionByStream?.[STREAM_ID], before.eventContentVersionByStream?.[STREAM_ID]);
      assert.equal(held(after, 1), held(before, 1), 'the rows beside it stay the same objects');
      assert.equal(held(after, 3), held(before, 3));
    });
  }

  for (const [what, newer] of [['alone', 0], ['together with a newer row', 1]] as const) {
    test(`a full chat takes rows that lie just below its newest ones, ${what}, ${mode}`, () => {
      const before = open([...rows(1, FULL), ...rows(FULL + 3, FULL + 7)]);
      const after = applyFetchedStreamEvents(before, wire(rows(FULL - 8, FULL + 7 + newer)), options);
      const seqs = new Set(after.events.map((event) => event.daemon_seq));
      assert.deepEqual([after.events.length, seqs.has(FULL + 1), seqs.has(FULL + 2)], [FULL, true, true]);
    });
  }

  test(`the same page again returns the same state, ${mode}`, () => {
    const state = open(rows(1, 100));
    for (const page of [rows(85, 100), rows(37, 100), rows(100, 100)]) {
      assert.equal(applyFetchedStreamEvents(state, wire(page), options), state);
    }
  });

  test(`the same labelled page again returns the same state, ${mode}`, () => {
    const page = (thread: string) => [1, 2].map((seq) => row(seq, { raw: { assistant_composite: true,
      thread_origin: { direction: 'for', thread_ids: [thread] } } }));
    const labels = (state: PentacleStreamState) => selectSessionDetail(state, STREAM_ID,
      { visibleCount: 'all', emitRenderTelemetry: false })!.transcriptItems.map((item) => item.threadOrigin);
    const first = page(`thr-${'a'.repeat(32)}`);
    const plain = open([]);
    const assistant = { ...plain, sessions: plain.sessions.map((session) => ({ ...session, session_kind: 'assistant_composite' as const })) };
    // The label step takes the evidence out of the held rows; the page still carries it.
    const state = replaceThreadOrigins(applyFetchedStreamEvents(assistant, first, options), STREAM_ID, first);
    assert.equal(applyFetchedStreamEvents(state, wire(first), options), state);
    assert.equal(replaceThreadOrigins(state, STREAM_ID, wire(first)), state);
    assert.deepEqual(labels(state), Array(2).fill({ direction: 'for', threadIds: [`thr-${'a'.repeat(32)}`] }));

    const other = page(`thr-${'b'.repeat(32)}`);
    const next = replaceThreadOrigins(applyFetchedStreamEvents(state, wire(other), options), STREAM_ID, wire(other));
    assert.deepEqual(labels(next), Array(2).fill({ direction: 'for', threadIds: [`thr-${'b'.repeat(32)}`] }));
  });

  test(`a page changes only its own chat, also when another holds the same sequences, ${mode}`, () => {
    const other = rows(1, 3).map((event) => ({ ...event, stream_id: 'fixture:other', session_id: 'fixture:other', text: 'Other' }));
    const before = applyFetchedStreamEvents(open(rows(1, 3)), other);
    const after = applyFetchedStreamEvents(before, wire([row(1), row(2, { text: 'Second row' }), row(3)]), options);
    const of = (state: PentacleStreamState, id: string) => state.events.filter((event) => event.stream_id === id);
    assert.deepEqual(of(after, STREAM_ID).map((event) => event.text), ['Row 1', 'Second row', 'Row 3']);
    of(after, 'fixture:other').forEach((event, index) => assert.equal(event, of(before, 'fixture:other')[index]));
    assert.equal(after.eventContentVersionByStream?.['fixture:other'], before.eventContentVersionByStream?.['fixture:other']);
  });
}

test('an older page again, and one that a full chat has no room for, return the same state', () => {
  const small = applyFetchedStreamEvents(open(rows(65, 128)), wire(rows(1, 64)));
  assert.equal(small.events.length, 128);
  assert.equal(applyFetchedStreamEvents(small, wire(rows(1, 64))), small);
  const full = open(rows(101, 100 + FULL));
  assert.equal(applyFetchedStreamEvents(full, wire(rows(37, 100))), full);
});

// The daemon's own test holds its encoder to this file.
const preview = JSON.parse(readFileSync(new URL('./fixtures/oversized-event-preview.json', import.meta.url), 'utf8')) as PentacleEvent;
const previewText = String(preview.raw?.peer_payload);
const start = previewText.slice(0, previewText.indexOf('\n\n['));
const full: PentacleEvent = { ...preview, text: `[from testhost:peer] ${start} and all the rest`,
  raw: { ...preview.raw, peer_payload: `${start} and all the rest`, detail: 'left out of the preview' } };
const next: PentacleEvent = { ...preview, daemon_seq: 8, text: 'next', raw: { ...preview.raw, jsonl_record_uuid: 'record-8', peer_payload: 'next' } };
const asText = (event: PentacleEvent, text: string): PentacleEvent => ({ ...event, kind: 'USER', text, raw: { source: 'jsonl' } });

for (const [what, whole, short] of [
  ['a peer message', full, preview],
  ['an ordinary message', asText(full, `${start} and all the rest`), asText(preview, preview.text)],
] as const) {
  test(`a shortened preview never replaces the full text, ${what}`, () => {
    const before = applyFetchedStreamEvents(initialPentacleStreamState, [whole]);
    assert.equal(applyFetchedStreamEvents(before, [structuredClone(short)]), before);
    const after = applyFetchedStreamEvents(before, [structuredClone(short), next]);
    assert.deepEqual([after.events.length, held(after, 7) === held(before, 7)], [2, true]);
  });

  test(`the full row replaces its preview, ${what}`, () => {
    const before = applyFetchedStreamEvents(initialPentacleStreamState, [short]);
    const after = applyFetchedStreamEvents(before, [whole]);
    assert.deepEqual([held(after, 7).text, held(after, 7).raw], [whole.text, whole.raw]);
  });
}

test('only the closing sentence at the end, after the start of the held text, makes a preview', () => {
  const before = applyFetchedStreamEvents(initialPentacleStreamState, [asText(full, `${start} and all the rest`)]);
  for (const text of [`${preview.text} More.`, `Other text${preview.text.slice(start.length)}`, start]) {
    assert.equal(held(applyFetchedStreamEvents(before, [asText(preview, text)]), 7).text, text);
  }
});

test('an own message keeps its caption and picture, and a changed receipt shows', () => {
  const sent = sendOptimisticMessage(open([]), { streamId: STREAM_ID, text: 'My caption', optimisticId: 'own-1', requestId: 'request-1',
    createdAt: START, windowStartedAt: START, attachments: [{ key: 'local:photo', mime: 'image/jpeg', uri: 'file:///photo.jpg' } as ChatAttachment] });
  const echo = row(1, { text: `Look at the image file at /images/${'a'.repeat(64)}.jpg, then respond to: My caption`, optimistic_id: 'own-1', request_id: 'request-1',
    raw: { receipt_state: 'accepted' }, attachments: [{ key: 'a'.repeat(64), mime: 'image/jpeg' }] });
  const before = reconcileOptimisticSendWithServerEvent(sent, 'own-1', echo);
  const own = held(before, 1);
  assert.deepEqual([own.text, own.attachments?.length], ['My caption', 1]);
  assert.equal(applyFetchedStreamEvents(before, wire([echo])), before, 'the saved row says the same');
  const after = applyFetchedStreamEvents(before, wire([{ ...echo, raw: { receipt_state: 'landed' } }]));
  assert.deepEqual([held(after, 1).raw?.receipt_state, held(after, 1).text, held(after, 1).attachments?.length], ['landed', 'My caption', 1]);
  assert.equal(after.events.length, 1);
});
