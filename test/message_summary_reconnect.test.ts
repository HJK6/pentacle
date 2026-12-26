import test from 'node:test';
import assert from 'node:assert/strict';
import { ChatStoreController } from '../renderer/src/chat_store_controller';

const STREAM = 'host:ordinary';
const session = { stream_id: STREAM, session_name: 'ordinary', provider: 'claude', host: 'host', status: 'open' };
const message = (summary?: unknown) => ({ host: 'host', session_name: 'ordinary', stream_id: STREAM, daemon_seq: 1,
  request_id: 'send-1', kind: 'USER', provider: 'claude', text: 'My own words.', timestamp: '2026-12-24T00:00:00Z',
  ...(summary !== undefined && { summary }) });

function mounted(t: { after: (fn: () => void) => void }) {
  const store = new ChatStoreController();
  t.after(() => store.dispose());
  store.applyFrame({ type: 'snapshot', connected: true, events: [], sessions: [session] } as never);
  store.applyFrame({ type: 'stream_events', stream_id: STREAM, events: [message()] } as never);
  const shown = () => store.selectSessionDetail(STREAM, { includeDraft: false })!.transcriptItems[0].summary?.text;
  store.applyFrame({ type: 'message.summary', stream_id: STREAM, message_id: 'send-1', summary: { text: 'Pushed', revision: 2 } } as never);
  assert.equal(shown(), 'Pushed');
  return { store, shown };
}

for (const [name, drop] of [
  ['a daemon reconnect', (store: ChatStoreController) => store.applyFrame({ type: '__reconnect', generation: 1, next_generation: 2 } as never)],
  ['losing the Web host', (store: ChatStoreController) => store.webHostDisconnected(1)],
] as const) {
  test(`${name} forgets pushed summaries, and the next read brings the saved one back`, t => {
    const view = mounted(t);
    drop(view.store);
    assert.equal(view.shown(), undefined);
    assert.equal(view.store.getState().messageSummaries, undefined);
    view.store.applyFrame({ type: 'stream_events', stream_id: STREAM, events: [message({ text: 'Saved', revision: 2 })] } as never);
    assert.equal(view.shown(), 'Saved');
  });
}
