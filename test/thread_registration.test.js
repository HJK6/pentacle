'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { registeredSendGuard } = require('../renderer/next/thread_chat');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

test('a registered dispatch accepts a new connection only to the same account and exact thread binding', async () => {
  const namespace = 'a'.repeat(64), threadId = wire.show.thread_id;
  const chat = { stream_id: 'example:registered', generation: 'original-generation' };
  let scope = { namespace, connectionGeneration: '1' };
  let shown = { ...wire.show, chat, lead: chat, append_protocol: 'composite_v2', append_target: null };
  let read = () => shown;
  const cc = { threadScopeGet: async () => scope, threadShow: async (...args) => { assert.deepEqual(args, [namespace, threadId, 'composite_v2', 'refresh']); return read(); } };
  const guard = registeredSendGuard({ cc, namespace, threadId, streamId: chat.stream_id, generation: chat.generation });
  await guard();
  scope = { namespace, connectionGeneration: '2' }; await guard();
  shown = { ...shown, chat: { ...chat, generation: 'successor' }, lead: { ...chat, generation: 'successor' } };
  await assert.rejects(guard(), /thread’s agent changed/);
  shown = { ...shown, chat, lead: chat };
  read = () => { scope = { namespace, connectionGeneration: '3' }; return shown; };
  await assert.rejects(guard(), /Couldn’t verify/);
  read = () => shown; scope = { namespace: 'b'.repeat(64), connectionGeneration: '3' };
  await assert.rejects(guard(), /Couldn’t verify/);
});
