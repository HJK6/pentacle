'use strict';

// The browser gate owns its disposable daemon and may synthesize a read-side
// question notification. Open the real Questions heading callback so chat
// layout scenarios can arrange panes without restoring the retired rail list.
function installLinkedChatFixture() {
  const Native = window.WebSocket;
  let socket;
  let sequence = 0;
  window.WebSocket = new Proxy(Native, {
    construct(target, args, newTarget) {
      const next = Reflect.construct(target, args, newTarget);
      if (new URL(String(args[0]), location.href).pathname.replace(/\/+$/, '') === '/cc') socket = next;
      return next;
    },
  });
  window.__fixtureOpenLinkedChat = (streamId, visible = false) => {
    if (!socket || socket.readyState !== Native.OPEN) throw new Error('fixture chat socket unavailable');
    const session = window.PentacleChatStore.getState().sessions.find(row => row.stream_id === streamId);
    if (!session) throw new Error('fixture chat is not in the authorized inventory: ' + streamId);
    const id = `browser-fixture-chat-${++sequence}`;
    const question = { question_id: id, title: 'Fixture chat link', body: 'Choose one.',
      producer_stream_id: streamId, spec_id: null, state: 'open', response_mode: 'single_choice',
      options: [{ label: 'Yes', value: 'yes' }] };
    const notice = { notification_id: id + '-notice', producer: 'agent_question.v1',
      state: 'open', title: question.title, answer_to_stream_id: streamId, question };
    const emit = notification => socket.dispatchEvent(new MessageEvent('message', {
      data: JSON.stringify({ event: 'chat-stream:frame', args: [{ type: 'notification', notification }], fixture: true }),
    }));
    emit(notice);
    try {
      if (visible && document.querySelector('.questions-face')?.closest('[hidden]')) {
        document.querySelector('.rail [aria-label^="Questions"]').click();
      }
      const heading = () => document.querySelector(`[data-testid="next-question-heading-${id}"]`);
      if (!heading()) {
        document.querySelector('.questions-face .nq-back')?.click();
        document.querySelector(`[data-testid="next-question-row-${id}"]`)?.click();
      }
      if (!heading()) throw new Error('fixture Questions heading unavailable: ' + streamId);
      if (visible && heading().closest('[hidden]')) throw new Error('question heading is hidden');
      heading().click();
    } finally {
      emit({ ...notice, state: 'closed', question: { ...question, state: 'closed' } });
    }
    return true;
  };
}

async function openLinkedChat(session, streamId, visible = false) {
  return session.eval(`window.__fixtureOpenLinkedChat(${JSON.stringify(streamId)}, ${visible})`);
}

// The standalone chat's existing header switch remains the chat list.
async function openChatList(session, streamId = 'local:web-gate-1') {
  if (!await session.eval("!!document.querySelector('.chat-card:not([hidden]) .next-chat-title')")) {
    await openLinkedChat(session, streamId);
  }
  await session.click('.chat-card:not([hidden]) .next-chat-title');
}

module.exports = { installLinkedChatFixture, openLinkedChat, openChatList };
