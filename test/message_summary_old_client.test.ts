// What lets a client built before summaries keep working: it ignores a field and a frame type it does not know.
import test from 'node:test';
import assert from 'node:assert/strict';
import { ChatStoreController } from '../renderer/src/chat_store_controller';
import { readTimelinePage } from '../renderer/next/threads_read_model';
import wire from '../pentacle-chat-core/tests/fixtures/thread-wire-v1.json';

const STREAM = 'peer:ordinary-chat';
const event = { host: 'peer', provider: 'claude', stream_id: STREAM, session_name: 'ordinary-chat', daemon_seq: 5,
  timestamp: '2026-12-23T12:00:00Z', kind: 'USER', text: 'My words', request_id: 'send-9' };
const added = { text: 'short', revision: 1 };

function store(t: { after: (fn: () => void) => void }, row: Record<string, unknown>) {
  const controller = new ChatStoreController();
  t.after(() => controller.dispose());
  controller.applyFrame({ type: 'snapshot', connected: true, events: [],
    sessions: [{ stream_id: STREAM, host: 'peer', session_name: 'ordinary-chat', provider: 'claude' }] });
  controller.applyFrame({ type: 'stream_events', stream_id: STREAM, events: [row] });
  return controller;
}

test('an unknown field on a chat event changes no transcript row', t => {
  const rows = (row: Record<string, unknown>) => store(t, row).selectSessionDetail(STREAM)!.transcriptItems;
  assert.deepEqual(rows({ ...event, not_yet_known: added }), rows(event));
});

test('an unknown frame type changes nothing and notifies nobody', t => {
  const controller = store(t, event);
  let notified = 0;
  controller.subscribe(() => { notified++; });
  const before = controller.getState();
  controller.applyFrame({ type: 'message.not_yet_known', stream_id: STREAM, message_id: 'send-9', summary: added });
  assert.equal(controller.getState(), before);
  assert.equal(notified, 0);
});

test('an unknown field on a thread history row does not refuse the page', () => {
  const [first, ...rest] = wire.timeline.entries;
  const page = (entry: object) => readTimelinePage({ ...wire.timeline, entries: [entry, ...rest] });
  assert.deepEqual(page({ ...first, not_yet_known: added }), page(first));
});
