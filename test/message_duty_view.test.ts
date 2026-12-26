import test from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import { ChatStoreController } from '../renderer/src/chat_store_controller';
import { renderTranscriptTimelineHtml, replaceTranscriptHtml } from '../renderer/src/shared_transcript_view';
import { resolveMessageDuty } from '../pentacle-chat-core/src/services/messageDuty';

const STREAM = 'host:assistant';
const THREAD = `thr-${'a'.repeat(32)}`;
const OTHER = `thr-${'b'.repeat(32)}`;
const LABEL = { id: THREAD, title: 'Phone editor', hue: 210, mark: 'P', writable: false };
const session = { stream_id: STREAM, session_name: 'assistant', session_kind: 'assistant_composite', provider: 'claude', host: 'host', status: 'open' };

function history(duty?: unknown, ids: string[] = [THREAD]) {
  return { host: 'host', session_name: 'assistant', stream_id: STREAM, daemon_seq: 1, message_id: 'message-1', kind: 'USER', provider: 'composite', text: 'Please fix the editor.',
    timestamp: '2026-12-24T00:00:00Z', raw: { assistant_composite: true, thread_origin: { direction: 'for', thread_ids: ids,
      ...(ids.length === 1 && { thread_id: ids[0] }), ...(duty !== undefined && { duty }) } } };
}
const frame = (state: unknown, revision: number, threadId = THREAD) => ({ type: 'message.duty', stream_id: STREAM, message_id: 'message-1',
  duty: { thread_id: threadId, state, revision } });

function mounted(t: { after: (fn: () => void) => void }, first: ReturnType<typeof history>) {
  const store = new ChatStoreController();
  const dom = new JSDOM('<div><div id="thread"></div></div>');
  t.after(() => { store.dispose(); dom.window.close(); });
  store.applyFrame({ type: 'snapshot', connected: true, events: [], sessions: [session] } as never);
  store.applyFrame({ type: 'stream_events', stream_id: STREAM, events: [first] } as never);
  store.replaceThreadOrigins(STREAM, [first] as never);
  const host = dom.window.document.querySelector<HTMLElement>('#thread')!;
  const items = () => store.selectSessionDetail(STREAM, { includeDraft: false })!.transcriptItems;
  const line = () => {
    replaceTranscriptHtml(host, renderTranscriptTimelineHtml({ streamId: STREAM, transcriptItems: items() } as never, undefined,
      { assistantThreadLabels: new Map([[THREAD, LABEL], [OTHER, { ...LABEL, id: OTHER, title: 'Other' }]]) } as never));
    return host.querySelector('.assistant-thread-input-labels')?.textContent ?? null;
  };
  return { store, host, line, apply: (value: unknown) => store.applyFrame(value as never) };
}

test('each of the four states shows with the thread name and updates on a push with no new read', t => {
  const view = mounted(t, history({ state: 'waiting', revision: 1 }));
  assert.equal(view.line(), 'Phone editor· Waiting');
  const events = view.store.getState().events;
  for (const [index, [state, word]] of [['working', 'Working'], ['acknowledged', 'Acknowledged'], ['answered', 'Answered']].entries()) {
    view.apply(frame(state, index + 2));
    assert.equal(view.line(), `Phone editor· ${word}`);
  }
  assert.equal(view.store.getState().events, events, 'no reload and no new event');
});

test('a null state removes the line, and a lower revision or a stale read cannot bring it back', t => {
  const view = mounted(t, history({ state: 'working', revision: 2 }));
  view.apply(frame(null, 3));
  assert.equal(view.line(), 'Phone editor');
  view.apply(frame('working', 2));
  assert.equal(view.line(), 'Phone editor');
  view.store.replaceThreadOrigins(STREAM, [history({ state: 'working', revision: 2 })] as never);
  assert.equal(view.line(), 'Phone editor');
});

test('a newer history read wins over an older push, and a lower pushed revision is ignored', t => {
  const view = mounted(t, history({ state: 'answered', revision: 5 }));
  view.apply(frame('working', 4));
  assert.equal(view.line(), 'Phone editor· Answered');
});

test('a push before the read carries no state shows once the message is labelled', t => {
  const view = mounted(t, history());
  view.apply(frame('waiting', 1));
  assert.equal(view.line(), 'Phone editor· Waiting');
});

test('a reconnect drops pushed states so the next read decides', t => {
  const view = mounted(t, history());
  view.apply(frame('working', 2));
  view.apply({ type: '__reconnect', generation: 1, next_generation: 2 });
  assert.equal(view.line(), 'Phone editor');
  view.apply(frame('working', 2));
  view.store.webHostDisconnected(1);
  assert.equal(view.line(), 'Phone editor', 'a lost Web host drops them too');
});

test('losing the accepted origins drops pushed states, so a later read decides', t => {
  const view = mounted(t, history());
  view.apply(frame('working', 2));
  view.store.replaceThreadOrigins(STREAM, null);
  view.store.replaceThreadOrigins(STREAM, [history()] as never);
  assert.equal(view.line(), 'Phone editor', 'a return missed meanwhile leaves no old state');
});

test('nothing shows without the field, without the label, for another thread or for a malformed frame', t => {
  const view = mounted(t, history());
  assert.equal(view.line(), 'Phone editor');
  for (const bad of [frame('asleep', 1), frame('working', 0), frame('working', 1, OTHER),
    { type: 'message.duty', stream_id: STREAM, message_id: 'message-1', duty: null }]) {
    view.apply(bad);
    assert.equal(view.line(), 'Phone editor', JSON.stringify(bad));
  }
  view.store.replaceThreadOrigins(STREAM, null);
  view.apply(frame('working', 9));
  assert.equal(view.line(), null, 'no accepted origin, no line');
  const two = { direction: 'for' as const, threadIds: [THREAD, OTHER] };
  assert.equal(resolveMessageDuty({ [STREAM]: { 'message-1': { threadId: THREAD, state: 'working', revision: 1 } } }, STREAM, 'message-1', two), undefined);
});
