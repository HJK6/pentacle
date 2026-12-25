'use strict';
// Two browsers share one Web host, and the host has one connection to the service.
const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const path = require('node:path');
const WebSocket = require('ws');
const { createWsBridge } = require('../server/ws_bridge');
const { createCcHandlers, createCollector } = require('../main/cc_handlers');

function loadClient(FakeWebSocket) {
  const clientPath = require.resolve('../main/chat_stream_client');
  const wsPath = require.resolve('ws');
  const originals = [require.cache[clientPath], require.cache[wsPath]];
  delete require.cache[clientPath];
  require.cache[wsPath] = { id: wsPath, filename: wsPath, loaded: true, exports: FakeWebSocket };
  const client = require('../main/chat_stream_client');
  delete require.cache[clientPath];
  delete require.cache[wsPath];
  if (originals[0]) require.cache[clientPath] = originals[0];
  if (originals[1]) require.cache[wsPath] = originals[1];
  return client;
}

function host(t) {
  class FakeWebSocket extends EventEmitter {
    constructor() { super(); this.readyState = WebSocket.OPEN; this.sent = []; FakeWebSocket.last = this; }
    send(raw) { this.sent.push(JSON.parse(raw)); }
    ping() {}
    terminate() {}
  }
  for (const state of ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED']) FakeWebSocket[state] = WebSocket[state];
  const client = loadClient(FakeWebSocket);
  client._readToken = () => '';
  const collector = createCollector();
  const bridge = createWsBridge({ table: collector.table, logger: { warn() {} } });
  client.init({ chatStream: { heartbeatMs: 30000 } }, frame => bridge.broadcast('chat-stream:frame', frame));
  createCcHandlers({ CONFIG: { chatStream: {} }, chatStreamClient: client, harness: true }).register(collector);
  const service = FakeWebSocket.last;
  const answer = frame => service.emit('message', Buffer.from(JSON.stringify(frame)));
  service.emit('open');
  answer({ type: 'welcome' });
  answer({ type: 'snapshot', events: [], sessions: [] });
  t.after(() => client.destroy());

  let calls = 0;
  const browser = () => {
    const socket = { frames: [], send(raw) { this.frames.push(JSON.parse(raw)); } };
    bridge.addSocket(socket);
    socket.invoke = (method, ...args) => {
      const id = ++calls;
      return bridge.handleMessage(socket, JSON.stringify({ id, method, args })).then(() => socket.frames.find(frame => frame.id === id));
    };
    socket.pushed = () => socket.frames.filter(frame => frame.event === 'chat-stream:frame').map(frame => frame.args[0]);
    socket.replies = () => socket.frames.filter(frame => Object.hasOwn(frame, 'id'));
    socket.clear = () => { socket.frames.length = 0; };
    return socket;
  };
  const owner = browser(), guest = browser();
  owner.clear(); guest.clear();
  const asked = async type => {
    for (let turn = 0; turn < 50; turn++) {
      const frame = service.sent.findLast(sent => sent.type === type);
      if (frame) return frame;
      await new Promise(resolve => setImmediate(resolve));
    }
    return undefined;
  };
  return { bridge, service, answer, browser, owner, guest, asked };
}

const sendResult = requestId => ({ type: 'send.result', request_id: requestId, to_stream_id: 'laptop:lead', delivery: 'landed' });
const sendArgs = requestId => ['laptop', 'lead', 'Words only the sender typed', requestId, 'optimistic-1', undefined, {}];
const receipt = requestId => ({ request_id: requestId, to_stream_id: 'laptop:lead', state: 'landed', delivery: 'landed' });

// The page's own send and recovery logic, as the Web bundle builds it.
function loadPage() {
  const { outputFiles } = require('esbuild').buildSync({ bundle: true, platform: 'node', format: 'cjs', write: false,
    stdin: { resolveDir: path.join(__dirname, '..'), contents: "export { ChatStoreController } from './renderer/src/chat_store_controller';"
      + " export { initialPentacleStreamState } from 'pentacle-chat-core';" } });
  const built = { exports: {} };
  new Function('module', 'exports', 'require', outputFiles[0].text)(built, built.exports, require);
  return built.exports;
}

test('a send result reaches only the browser that sent', async t => {
  const { answer, asked, owner, guest } = host(t);
  const sending = owner.invoke('chat-stream:send', ...sendArgs('send-1'));
  assert.ok(await asked('send'));
  answer(sendResult('send-1'));
  await sending;
  assert.deepEqual(owner.pushed().map(frame => frame.type), ['send.result']);
  assert.equal(owner.replies()[0].result.ok, true);
  assert.deepEqual(guest.frames, []);
});

test('a later result for a settled send still reaches the sending browser alone', async t => {
  const { bridge, answer, asked, owner, guest } = host(t);
  const sending = owner.invoke('chat-stream:send', ...sendArgs('send-3'));
  assert.ok(await asked('send'));
  answer(sendResult('send-3'));
  await sending;
  owner.clear();
  answer({ ...sendResult('send-3'), delivery: 'not_landed', state: 'not_landed' });
  assert.deepEqual(owner.pushed().map(frame => frame.delivery), ['not_landed']);
  assert.deepEqual(guest.frames, []);

  bridge.removeSocket(owner);
  owner.clear();
  answer(sendResult('send-3'));
  assert.deepEqual(owner.frames, []);
  assert.deepEqual(guest.frames, []);
});

test('after the sending browser is gone its result reaches nobody, and the new page fetches it', async t => {
  const { bridge, answer, asked, browser, owner, guest } = host(t);
  const sending = owner.invoke('chat-stream:send', ...sendArgs('send-2'));
  assert.ok(await asked('send'));
  bridge.removeSocket(owner);
  const again = browser();
  again.clear(); guest.clear();
  answer(sendResult('send-2'));
  await sending;
  assert.deepEqual(guest.frames, []);
  assert.deepEqual(again.frames, []);

  const reading = again.invoke('chat-stream:send-receipt', 'laptop:lead', 'send-2');
  assert.ok(await asked('send.receipt.get'));
  // A receipt that lands late answers the read with the send's own result first.
  answer(sendResult('send-2'));
  answer({ type: 'send.receipt.get.ok', request_id: 'send-2', found: true, receipts: [receipt('send-2')] });
  await reading;
  assert.deepEqual(again.pushed().map(frame => frame.type), ['send.result']);
  assert.equal(again.replies()[0].result.receipts[0].delivery, 'landed');
  assert.deepEqual(guest.frames, []);
});

test('an answer nobody waits for reaches no browser, while pushes still reach both', async t => {
  const { answer, owner, guest } = host(t);
  for (const frame of [
    { type: 'thread_ledger.timeline.ok', request_id: 'gone-1', thread_id: 'thr-1', entries: [{ text: 'Words of a thread' }] },
    { type: 'thread_ledger.thread.show.error', request_id: 'gone-2', error: 'x' },
    sendResult('gone-3'),
    { type: 'send.receipt.get.ok', request_id: 'gone-4', found: true },
    { type: 'work_lanes.show.delta', request_id: 'gone-6', lane: { lane_id: 'lane-1' } },
    { type: 'fetch_blob.chunk', request_id: 'gone-7', content_b64: 'V29yZHM=' },
    { type: 'request_stream_events.ok', request_id: 'gone-5', stream_id: 'laptop:lead', events: [] },
  ]) answer(frame);
  assert.deepEqual(owner.frames, []);
  assert.deepEqual(guest.frames, []);
  answer({ type: 'chat.event', event: { stream_id: 'laptop:lead', daemon_seq: 1, kind: 'ASSISTANT', text: 'Hello' } });
  assert.equal(owner.pushed().length, 1);
  assert.equal(guest.pushed().length, 1);
});

test('a late transcription cannot answer another browser that picked the same id', async t => {
  const { answer, asked, owner, guest } = host(t);
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const audio = { request_id: 'take-1', blob_sha: 'c'.repeat(64), mime: 'audio/wav' };
  const timedOut = owner.invoke('chat-stream:transcribe-blob', audio);
  const asking = await asked('transcribe_blob');
  t.mock.timers.tick(120000);
  assert.equal((await timedOut).result.ok, false);

  const sending = guest.invoke('chat-stream:send', ...sendArgs('take-1'));
  assert.ok(await asked('send'));
  answer({ type: 'transcribe_blob.ok', request_id: asking.request_id, text: 'Words the owner spoke' });
  answer(sendResult('take-1'));
  assert.equal((await sending).result.delivery, 'landed');
  assert.ok(!JSON.stringify(guest.frames).includes('Words the owner spoke'));

  const again = owner.invoke('chat-stream:transcribe-blob', audio);
  await new Promise(resolve => setImmediate(resolve));
  const retried = await asked('transcribe_blob');
  answer({ type: 'transcribe_blob.ok', request_id: retried.request_id, text: 'Words the owner spoke' });
  const reply = (await again).result;
  assert.deepEqual([reply.request_id, reply.text], ['take-1', 'Words the owner spoke'], 'the page keeps its own id');
});

test('a page that loses its socket mid-send settles the message from its own receipt read', async t => {
  const { bridge, answer, asked, browser, service, owner, guest } = host(t);
  const { ChatStoreController, initialPentacleStreamState } = loadPage();
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const page = new ChatStoreController({ ...initialPentacleStreamState, connected: true,
    sessions: [{ stream_id: 'laptop:lead', host: 'laptop', session_name: 'lead', provider: 'claude', session_generation: 'g1' }] });
  t.after(() => page.dispose());
  let socket, waiting = new Set();
  const connect = next => {
    socket = next;
    const record = next.send.bind(next);
    next.send = raw => {
      record(raw);
      const frame = JSON.parse(raw);
      if (socket === next && frame.event === 'chat-stream:frame') page.applyFrame(frame.args[0]);
    };
  };
  const lost = () => Object.assign(new Error('pentacle web host connection lost'), { code: 'pentacle_web_host_connection_lost', webEpoch: 1 });
  const call = (method, ...args) => new Promise((resolve, reject) => {
    if (!socket) return reject(lost());
    const asker = socket;
    waiting.add(reject);
    asker.invoke(method, ...args).then(reply => { if (socket === asker) { waiting.delete(reject); resolve(reply.result); } });
  });
  page.setSendBridge(({ text, requestId, optimisticId }) => call('chat-stream:send', 'laptop', 'lead', text, requestId, optimisticId, undefined, {}));
  page.setSendReceiptBridge(({ streamId, requestId, originalRequest }) => call('chat-stream:send-receipt', streamId, requestId, originalRequest));
  connect(owner);
  const turn = async () => { for (let i = 0; i < 20; i++) await new Promise(resolve => setImmediate(resolve)); };

  const optimisticId = page.sendTurn('laptop:lead', 'Words only the sender typed');
  const sent = await asked('send');
  const status = () => page.getState().optimisticSends[optimisticId].status;

  page.webHostDisconnected(1);
  bridge.removeSocket(socket);
  socket = null;
  for (const reject of waiting) reject(lost());
  waiting = new Set();
  await turn();
  const again = browser();
  again.clear(); guest.clear();
  connect(again);
  page.webHostReady(2);
  await turn();
  assert.equal(service.sent.filter(frame => frame.type === 'send').length, 1, 'the outstanding send is not sent twice');
  assert.equal(status(), 'indeterminate');

  answer(sendResult(sent.request_id));
  await turn();
  assert.deepEqual(again.pushed(), []);
  assert.equal(status(), 'indeterminate');

  t.mock.timers.tick(20000);
  await turn();
  const reading = service.sent.findLast(frame => frame.type === 'send.receipt.get');
  assert.ok(reading, 'the page asks for its receipt');
  answer({ type: 'send.receipt.get.ok', request_id: reading.request_id, found: true, receipts: [receipt(sent.request_id)] });
  await turn();
  assert.equal(status(), 'acked');
  assert.deepEqual(guest.frames, []);
});
