import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  applyPentacleEvent, applySnapshotWithOptimisticReconciliation, initialPentacleStreamState,
  sendOptimisticMessage, threadRecordAppend, threadVideoTarget, startMessage, acceptsThreadMedia,
  matchesVideoEcho, peekEventsForStream,
  sameChatVideo, hasChatVideo, type PentacleEvent, type PentacleStreamState, type ChatAttachment,
} from '../src/index.ts';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/chat_video_attachment_v1.json', import.meta.url), 'utf8'));
const film: ChatAttachment = fixture.valid[0].attachment;
const other = { ...film, upload_id: 'vid-' + 'b'.repeat(32) };
const image = { key: 'c'.repeat(64), mime: 'image/png' };
const show = { type: 'thread_ledger.thread.show.ok' as const, title: 'Example', thread_id: 't',
  canonical_thread_id: 't', merged_into: null, state: 'open', append_protocol: 'composite_v2',
  media_protocol: 'thread_media_v1', operator_video_target: 'assignment-A' };
const media = { attachments: [film], operator_video_target: show.operator_video_target };
const request = { ...media, thread_id: 't', request_id: 'request-1', input: '' };

test('video identity needs exactly one upload with the same prepared key', () => {
  assert.ok(hasChatVideo([film, image]));
  assert.ok(sameChatVideo([film], [{ ...film }]));
  for (const list of [[], [other], [image], [film, film], [{ ...film, key: image.key }]]) {
    assert.equal(sameChatVideo([film], list), false);
  }
});

test('a thread video stays bound to the authorized open assignment', () => {
  assert.equal(threadVideoTarget(show, 't'), 'assignment-A');
  assert.equal(threadVideoTarget(show, 'other'), undefined);
  for (const input of ['   ', '  Cafe\u0301  ']) {
    assert.equal(threadRecordAppend({...request, input}).input, input);
    if (!input.trim()) assert.throws(() => threadRecordAppend({thread_id:'t', request_id:'r', input}));
  }
  const append = threadRecordAppend(request);
  assert.deepEqual(append, { type: 'thread_ledger.thread.append.v2', ...request });
  assert.equal(acceptsThreadMedia(append, show), true);
  for (const patch of [{ state: 'parked' }, { state: 'finished' }, { merged_into: 'next' },
    { canonical_thread_id: 'next' }, { media_protocol: undefined }, { append_protocol: 'composite_v1' },
    { operator_video_target: undefined }, { operator_video_target: ' ' }]) {
    assert.equal(threadVideoTarget({ ...show, ...patch }, 't'), undefined);
    assert.equal(acceptsThreadMedia(append, { ...show, ...patch }), false);
  }
  assert.equal(acceptsThreadMedia(append, { ...show, operator_video_target: 'assignment-B' }), false);
  assert.equal(acceptsThreadMedia({ attachments: [image] }, { media_protocol: 'thread_media_v1' }), true);
});

test('video cannot start, reopen, mix with other media, or lose its assignment', () => {
  assert.throws(() => startMessage('r', '', undefined, media));
  assert.throws(() => threadRecordAppend({ ...request, closed_decision: { route: 'reopen', expected_revision: 'a' } }));
  assert.throws(() => threadRecordAppend({ ...request, operator_video_target: undefined }));
  assert.throws(() => threadRecordAppend({ ...request, voice: { duration_s: 3 } }));
  for (const attachments of [[film, image], [film, other], [image], [{ ...film, upload_id: 'bad' }]]) {
    assert.throws(() => threadRecordAppend({ ...request, attachments }));
  }
});

const stream = 'fixture:chat';
const at = Date.parse('2026-01-01T00:00:00Z');
function initial(home = false): PentacleStreamState {
  return { ...initialPentacleStreamState, connected: true, sessions: [{
    stream_id: stream, host: 'fixture', provider: 'claude', session_name: 'chat',
    last_event_at: new Date(at).toISOString(), last_text: '', last_kind: '', draft: '',
    online: true, pending: false, working: false, session_generation: 'original',
    ...(home && { session_kind: 'assistant_composite' }),
  }] };
}
function queued(state = initial(), id = 'a', text = '', attachment = film) {
  return sendOptimisticMessage(state, { streamId: stream, optimisticId: id, requestId: 'send-' + id,
    text, attachments: [attachment], createdAt: at, windowStartedAt: at });
}
function echo(patch: Partial<PentacleEvent> = {}): PentacleEvent {
  return { daemon_seq: 1, kind: 'USER', text: '', host: 'fixture', provider: 'claude', session_name: 'chat',
    session_id: stream, stream_id: stream, timestamp: new Date(at + 1).toISOString(), optimistic_id: 'a',
    session_generation: 'original', attachments: [film], request_id: 'send-a', ...patch };
}
for (const mode of ['live', 'snapshot']) {
  const deliver = (state: PentacleStreamState, event: PentacleEvent) => mode === 'live'
    ? applyPentacleEvent(state, event)
    : applySnapshotWithOptimisticReconciliation(state, { events: [event], sessions: state.sessions }, at + 2);

  test(mode + ' reconciles only the intended video after a lost acknowledgment', () => {
    for (const text of ['', 'same']) {
      const state = queued(queued(initial(), 'a', text), 'b', text, other);
      const next = deliver(state, echo({ text }));
      assert.equal(next.events.filter(e => e.optimistic_id === 'a' && e.pending === false).length, 1);
      assert.equal(next.optimisticSends?.b?.status, 'queued');
      assert.equal(next.events.filter(e => e.optimistic_id === 'b' && e.pending).length, 1);
    }
  });

  test(mode + ' rejects a video echo with absent or conflicting identity', () => {
    for (const patch of [{ optimistic_id: undefined }, { optimistic_id: 'b' }, { attachments: undefined },
      { attachments: [other] }, { attachments: [{ ...film, key: image.key }] }, { attachments: [film, image] },
      { stream_id: 'elsewhere' }, { session_generation: undefined }, { session_generation: 'next' }]) {
      const next = deliver(queued(), echo(patch));
      assert.equal(next.optimisticSends?.a?.status, 'queued', JSON.stringify(patch));
      const local = next.events.find(e => e.optimistic_id === 'a' && e.client_origin);
      assert.equal(local?.pending, true, JSON.stringify(patch));
      assert.equal(local?.attachments?.[0]?.upload_id, film.upload_id);
    }
  });

  test(mode + ' requires the logical Home message ID even if the request rotates', () => {
    const event = echo({ session_generation: undefined, request_id: 'rotated', message_id: 'a' });
    const state = queued(initial(true));
    assert.equal(deliver(state, event).events.find(e => e.optimistic_id === 'a')?.pending, false);
    assert.equal(deliver(state, { ...event, message_id: 'b' }).optimisticSends?.a?.status, 'queued');
  });
}

test('live server video conflicts cannot hide a later canonical USER echo without a local send', () => {
  const proof = { stream_id: stream, optimistic_id: 'a', attachments: [film],
    video_home: false, session_generation: 'original' };
  let state = initial();
  const emit = (daemon_seq: number, patch: Partial<PentacleEvent> = {}) => {
    state = applyPentacleEvent(state, echo({ text: 'same', request_id: undefined,
      daemon_seq, timestamp: new Date(at + daemon_seq).toISOString(), ...patch }));
  };
  const matches = () => peekEventsForStream(state, stream)
    .filter(event => matchesVideoEcho(proof, event)).map(event => event.daemon_seq);

  assert.equal(state.optimisticSends?.a, undefined);
  emit(1, { optimistic_id: 'other' });
  emit(2, { attachments: [{ ...film, upload_id: 'vid-' + '9'.repeat(32) }] });
  emit(3, { attachments: [{ ...film, key: 'e'.repeat(64) }] });
  emit(4, { session_generation: 'other' });
  assert.deepEqual(matches(), []);
  assert.equal(state.optimisticSends?.a, undefined);

  emit(5);
  assert.deepEqual(matches(), [5]);
  emit(5);
  assert.deepEqual(matches(), [5]);
});
