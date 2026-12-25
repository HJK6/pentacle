// A thread message typed with the newer append reaches no chat, so its summary is pushed for thread:<id>.
import test from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import { ChatStoreController } from '../renderer/src/chat_store_controller';
const sharedView = require('../renderer/src/shared_transcript_view');
const { readTimelinePage } = require('../renderer/next/threads_read_model');
const { mountChat } = require('../renderer/next/chat');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

const input = { ...wire.timeline.entries[1], subject_kind: 'operator_message', subject_stream: 'thread:alpha',
  subject_id: 'request-1', full_text: true, text: 'Every word as typed into the thread.', source_missing: false };
const page = { ...wire.timeline, entries: [input],
  next_key: [input.happened_at, input.subject_id, input.subject_kind, input.subject_stream] };

test('a pushed frame for thread:<id> attaches to that thread row through the store, with no new read', t => {
  const dom = new JSDOM('<section><div id="chat"></div></section>');
  const env = dom.window as any;
  env.PentacleChatView = sharedView;
  const store = new ChatStoreController();
  env.PentacleChatStore = store;
  const host = env.document.querySelector('#chat');
  const chat = mountChat(host);
  t.after(() => { chat.destroy(); store.dispose(); env.close(); });
  const points = () => [...host.querySelectorAll('.slot-chat-summary-points li')].map((node: any) => node.textContent);
  const push = (stream_id: string, text: string) => store.applyFrame({ type: 'message.summary', stream_id,
    message_id: 'request-1', summary: { text, revision: 1 } } as never);

  chat.ledger({ history: readTimelinePage(page).entries });
  push('thread:other', 'another thread');
  assert.deepEqual(points(), []);
  push('thread:alpha', 'pushed point');
  assert.deepEqual(points(), ['pushed point']);
});
