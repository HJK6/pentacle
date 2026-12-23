import test from 'node:test';
import assert from 'node:assert/strict';
import { ChatStoreController } from '../renderer/src/chat_store_controller';
import { initialPentacleStreamState } from '../pentacle-chat-core/src/services/pentacleStreamReducer';
import { mutatePentacleEventBuckets } from '../pentacle-chat-core/src/services/pentacleEventBuckets';
import { dedupeRecentEventsByStream } from '../pentacle-chat-core/src/services/pentacleEventUtils';

const target = 'fixture:chat';
const noise = 'fixture:pressure';
function row(streamId: string, daemon_seq: number, kind: string, text: string) {
  return { stream_id: streamId, host: 'fixture', session_name: streamId.split(':')[1],
    provider: 'claude', daemon_seq, kind, text, timestamp: '2026-09-28T10:00:00Z' };
}
function fixture() {
  const store = new ChatStoreController();
  store.applyFrame({ type: 'snapshot', sessions: [target, noise].map(stream_id => ({
    stream_id, host: 'fixture', session_name: stream_id.split(':')[1], status: 'open', working: false, provider: 'claude', session_kind: 'ordinary',
  })), events: [] });
  return store;
}
function pressure(store: ChatStoreController) {
  // Cross-stream traffic exceeds the real weighted cache budget. Both buckets
  // start with equal access ranks; the ordinary chat sorts before pressure.
  for (let i = 0; i < 30; i++) store.applyFrame({ type: 'chat.event', event: row(noise, 100 + i, 'TOOL_RESULT', 'noise'.repeat(50000)) });
}
function history(store: ChatStoreController) {
  store.applyFrame({ type: 'stream_events', stream_id: target, events: [
    row(target, 1, 'USER', 'Fixture user history'), row(target, 2, 'ASSIST_TEXT', 'Fixture assistant history'),
    row(target, 3, 'TOOL_RESULT', 'tool'.repeat(300000)),
    { ...row(target, 4, 'SYSTEM', 'Worked for 1s'), raw: { subtype: 'turn-summary' } },
  ] });
}

test('an attached chat retains its ordinary history under unrelated-stream cache pressure', () => {
  const store = fixture();
  store.setFocusedChatStreams([target]);
  history(store);
  pressure(store);
  const texts = store.selectSessionDetail(target, { includeDraft: false })!.transcriptItems.map(item => item.text);
  assert.ok(texts.includes('Fixture user history'));
  assert.ok(texts.includes('Fixture assistant history'));
});

test('leaving a chat releases its focus pin so inactive history remains evictable', () => {
  const store = fixture();
  store.setFocusedChatStreams([target]); history(store);
  store.setFocusedChatStreams([]); pressure(store);
  assert.equal(!!store.getState().eventBucketsByStream?.[target], false, 'inactive target is evicted');
});

test('focus changes preserve every attached pane and repeated synchronization is a no-op', () => {
  const store = fixture();
  store.setFocusedChatStreams([target, noise]);
  const before = store.getState();
  store.setFocusedChatStreams([noise, target, target]);
  assert.equal(store.getState(), before);
  store.setFocusedChatStreams([noise]);
  assert.equal(store.getState().eventBucketsByStream?.[target]?.pins.focused, undefined);
  assert.equal(store.getState().eventBucketsByStream?.[noise]?.pins.focused, true);
});

function bulk(streamId: string, count: number) {
  return Array.from({ length: count }, (_value, index) => row(streamId, 1000 + index, index % 6 === 0 ? 'USER' : 'TOOL_RESULT', `event ${index}`));
}

test('an attached chat that paged older history keeps more than the per-stream cap', () => {
  const store = fixture();
  store.setFocusedChatStreams([target]);
  store.setHistoryExpanded(target);
  store.applyFrame({ type: 'stream_events', stream_id: target, events: bulk(target, 900) });
  store.applyFrame({ type: 'stream_events', stream_id: target, events: bulk(target, 900).map(event => ({ ...event, daemon_seq: event.daemon_seq - 900 })) });
  assert.equal(store.getState().events.filter(event => event.stream_id === target).length, 1800);
  assert.equal(store.getState().eventBucketsByStream?.[target]?.events.length, 1800);
  store.applyFrame({ type: 'chat.event', event: row(target, 5000, 'ASSIST_TEXT', 'live after paging') });
  assert.equal(store.getState().eventBucketsByStream?.[target]?.events.length, 1801);
});

test('without paging the per-stream cap still evicts the oldest events', () => {
  const store = fixture();
  store.setFocusedChatStreams([target]);
  store.applyFrame({ type: 'stream_events', stream_id: target, events: bulk(target, 900) });
  store.applyFrame({ type: 'stream_events', stream_id: target, events: bulk(target, 900).map(event => ({ ...event, daemon_seq: event.daemon_seq + 900 })) });
  assert.equal(store.getState().events.filter(event => event.stream_id === target).length, 1200);
});

test('detaching a paged chat releases its expansion', () => {
  const store = fixture();
  store.setFocusedChatStreams([target, noise]);
  store.setHistoryExpanded(target);
  assert.deepEqual(store.getState().historyExpandedStreamIds, [target]);
  store.setFocusedChatStreams([noise]);
  assert.deepEqual(store.getState().historyExpandedStreamIds, []);
});

test('backfilled events evict chronological oldest while preserving protected events and survivor order', () => {
  const events = [{ ...row(target, 30, 'USER', 'newer'), timestamp: '2026-01-01T00:00:00Z' },
    { ...row(target, 10, 'USER', 'oldest'), timestamp: '2026-12-01T00:00:00Z' }, row(target, 20, 'USER', 'older'),
    { ...row(target, 5, 'USER', 'pending'), client_origin: true, optimistic_id: 'pending' }];
  const retention = { perStreamMaxEvents: 4 };
  let state = mutatePentacleEventBuckets(initialPentacleStreamState, { type: 'append', events }, retention);
  state = mutatePentacleEventBuckets(state, { type: 'append', events: [row(target, 40, 'ASSIST_TEXT', 'arrival')] }, retention);
  assert.deepEqual(state.eventBucketsByStream?.[target]?.events.map(event => event.text), ['newer', 'older', 'pending', 'arrival']);
  assert.deepEqual(dedupeRecentEventsByStream([...events, row(target, 40, 'ASSIST_TEXT', 'arrival')], 4).map(event => event.text),
    ['newer', 'older', 'pending', 'arrival'], 'fetched merge applies the same cap');

  const tied = [row(target, 30, 'USER', 'later'), row(target, Number.NaN, 'USER', 'missing'),
    row(target, 10, 'USER', 'first tie'), row(target, 10, 'USER', 'second tie'),
    { ...row(target, 1, 'USER', 'protected'), client_origin: true, optimistic_id: 'protected' }];
  state = mutatePentacleEventBuckets(initialPentacleStreamState, { type: 'append', events: tied }, { perStreamMaxEvents: 3 });
  assert.deepEqual(state.eventBucketsByStream?.[target]?.events.map(event => event.text), ['later', 'second tie', 'protected']);

  const protectedOnly = [1, 2, 3].map(seq => ({ ...row(target, seq, 'USER', `pending ${seq}`), client_origin: true, optimistic_id: `pending-${seq}` }));
  state = mutatePentacleEventBuckets(initialPentacleStreamState, { type: 'append', events: protectedOnly }, { perStreamMaxEvents: 2 });
  assert.deepEqual(state.eventBucketsByStream?.[target]?.events.map(event => event.text), ['pending 2', 'pending 3']);
});

test('registered Chat history keeps older photo and messages above the newer reply after a restart', () => {
  const store = fixture();
  const reply = { ...row(target, 106, 'ASSIST_TEXT', 'Newer reply'), timestamp: '2026-12-23T00:41:00Z', raw: { stop_reason: 'end_turn' } };
  const photo = { ...row(target, 101, 'USER', 'Older photo'), timestamp: '2026-12-22T18:30:00Z', attachments: [{ key: 'a'.repeat(64), mime: 'image/png' }] };
  const earlier = { ...row(target, 102, 'ASSIST_TEXT', 'Older reply'), timestamp: '2026-12-22T18:30:10Z', raw: { stop_reason: 'end_turn' } };
  store.setFocusedChatStreams([target]);
  store.applyFrame({ type: 'stream_events', stream_id: target, events: [reply] });
  store.applyFrame({ type: 'snapshot', sessions: store.getState().sessions.map(s => ({ ...s, session_generation: 'after-restart' })), events: [reply] });
  store.setHistoryExpanded(target);
  store.applyFrame({ type: 'stream_events', stream_id: target, events: [photo, earlier] });
  const items = store.selectSessionDetail(target, { visibleCount: 'all', includeDraft: false })!.transcriptItems;
  assert.deepEqual(items.filter(item => ['Older photo', 'Older reply', 'Newer reply'].includes(item.text)).map(item => item.text), ['Older photo', 'Older reply', 'Newer reply']);
  assert.equal(items.find(item => item.text === 'Older photo')?.attachments?.length, 1);
});
