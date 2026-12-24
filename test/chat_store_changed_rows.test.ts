import assert from 'node:assert/strict';
import test from 'node:test';
import { ChatStoreController } from '../renderer/src/chat_store_controller';

const CHAT = 'fixture:chat';
const row = (daemon_seq: number, fields = {}) => ({ stream_id: CHAT, host: 'fixture', session_name: 'chat', provider: 'claude',
  daemon_seq, kind: 'USER', message_id: `m-${daemon_seq}`, text: `Row ${daemon_seq}`, timestamp: new Date(Date.UTC(2026, 11, 24) + daemon_seq * 1000).toISOString(), ...fields });
function open() {
  const store = new ChatStoreController();
  store.applyFrame({ type: 'snapshot', events: [], sessions: [{ stream_id: CHAT, host: 'fixture', session_name: 'chat',
    status: 'open', working: false, provider: 'claude', session_kind: 'ordinary' }] });
  return store;
}
const page = (store: ChatStoreController, events: object[]) => store.applyFrame({ type: 'stream_events', stream_id: CHAT, events: structuredClone(events) });

test('a page that changes one held row and nothing else shows the new text', () => {
  const store = open();
  page(store, [row(1), row(2), row(3)]);
  assert.match(JSON.stringify(store.selectSessionDetail(CHAT, { includeDraft: false })), /Row 2/);
  page(store, [row(1), row(2, { text: 'Second row' }), row(3)]);
  const shown = store.selectSessionDetail(CHAT, { includeDraft: false })!.transcriptItems.map(item => item.text);
  assert.deepEqual(shown, ['Row 1', 'Second row', 'Row 3']);
});

test('a page of rows that already came live notifies nobody', t => {
  const store = open();
  t.after(() => store.dispose());
  for (let seq = 1; seq <= 20; seq++) store.applyFrame({ type: 'chat.event', event: row(seq) });
  let told = 0;
  t.after(store.subscribe(() => { told += 1; }));
  const state = store.getState();
  page(store, Array.from({ length: 10 }, (_, i) => row(11 + i)));
  page(store, [row(1), row(2)]);
  assert.deepEqual([told, store.getState() === state], [0, true]);
});
