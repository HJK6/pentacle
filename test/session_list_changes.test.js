'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createSessionListEncoder, createSessionListDecoder } = require('../main/session_list_changes');
const { createWsBridge } = require('../server/ws_bridge');

const row = (id, extra = {}) => ({ stream_id: id, title: `Chat ${id}`, status_card: { goal: 'g'.repeat(2000) }, working: false, ...extra });
const list = (...sessions) => ({ type: 'session.inventory', sessions });
const wire = value => JSON.parse(JSON.stringify(value));

test('changed fields rebuild exactly the complete list, whatever changed', () => {
  const encode = createSessionListEncoder(), decode = createSessionListDecoder();
  const lists = [
    list(row('a'), row('b')),
    list(row('a', { working: true, working_label: '1s' }), row('b')),
    list(row('a', { working: true, working_label: '2s' }), row('b')),
    list(row('a'), row('b')), // a field goes away
    list(row('b'), row('a')), // only the order
    list(row('c'), row('b'), row('a', { usage: null })), // a new chat
    list(row('b')), // chats close
    list(row('b'), row('c', { title: 'Again' })), // one comes back different
    { ...list(row('b')), extra: 1 },
    list(),
    list(row('a')),
  ];
  lists.forEach((frame, index) => {
    const { full, changes } = encode(frame);
    assert.equal(changes === null, index === 0);
    assert.deepEqual(decode(wire(changes || full)), wire(frame), `list ${index}`);
  });
});

test('one changed chat among many sends only its changed fields', () => {
  const encode = createSessionListEncoder(), rows = Array.from({ length: 100 }, (_, i) => row(`s${i}`));
  encode(list(...rows));
  const { full, changes } = encode(list(...rows.map((r, i) => i === 40 ? { ...r, last_activity: 'now' } : r)));
  assert.deepEqual(changes.changed, [['s40', { last_activity: 'now' }]]);
  assert.equal(changes.order, undefined);
  assert.ok(JSON.stringify(changes).length < 200 && JSON.stringify(full).length > 200000);
});

test('a list whose rows cannot be told apart is sent complete and starts over', () => {
  const encode = createSessionListEncoder(), decode = createSessionListDecoder();
  decode(wire(encode(list(row('a'))).full));
  const odd = list(row('a'), row('a')), sent = encode(odd);
  assert.equal(sent.changes, null);
  assert.deepEqual(decode(wire(sent.full)), wire(odd));
  const next = encode(list(row('a')));
  assert.equal(next.changes, null);
  assert.deepEqual(decode(wire(next.full)), wire(list(row('a'))));
});

test('a change without its base is refused, never applied to another list', () => {
  const encode = createSessionListEncoder(), decode = createSessionListDecoder();
  decode(wire(encode(list(row('a'))).full));
  encode(list(row('a', { working: true })));
  const later = encode(list(row('a', { working: true, title: 'New' })));
  assert.equal(decode(wire(later.changes)), null);
  assert.equal(createSessionListDecoder()(wire(later.changes)), null);
});

test('each tab gets one complete list first, and a tab that did not ask keeps complete lists', () => {
  const bridge = createWsBridge({ table: {} });
  const open = options => { const frames = [], decode = createSessionListDecoder();
    bridge.addSocket({ send: text => frames.push(JSON.parse(text).args[0]) }, options); return { frames, decode }; };
  const old = open(), first = open({ sessionListChanges: true });
  const lists = [list(row('a')), list(row('a', { working: true })), list(row('a', { working: true }), row('b'))];
  bridge.broadcast('chat-stream:frame', lists[0]);
  bridge.broadcast('chat-stream:frame', lists[1]);
  const second = open({ sessionListChanges: true });
  bridge.broadcast('chat-stream:frame', lists[2]);
  assert.deepEqual(old.frames, wire(lists));
  assert.deepEqual(first.frames.map(frame => 'sessions' in frame), [true, false, false]);
  assert.deepEqual(first.frames.map(first.decode), wire(lists));
  assert.deepEqual(second.frames.map(frame => 'sessions' in frame), [true]);
  assert.deepEqual(second.frames.map(second.decode), wire([lists[2]]));
});

test('a tab whose last list could not be sent recovers although nothing changes afterwards', async (t) => {
  const { WebSocketServer, WebSocket } = require('ws');
  const { createTransport } = require('../renderer/web_cc');
  const previous = global.WebSocket;
  global.WebSocket = WebSocket;
  const wire = new WebSocketServer({ host: '127.0.0.1', port: 0 });
  let transport;
  t.after(async () => { transport?.close(); for (const socket of wire.clients) socket.terminate();
    await new Promise(done => wire.close(done)); global.WebSocket = previous; });
  await new Promise(done => wire.once('listening', done));
  for (const failure of ['throws', 'reports']) {
    let current = list(row('a')), opened = 0, fail = false, shown = null;
    const bridge = createWsBridge({ logger: { warn() {} }, table: { 'chat-stream:get-state': { mode: 'invoke', handler: () => current } } });
    wire.removeAllListeners('connection');
    const connected = () => new Promise(done => wire.once('connection', () => setImmediate(done)));
    wire.on('connection', (socket) => {
      opened += 1;
      const send = socket.send.bind(socket);
      socket.send = (text, done) => {
        if (!fail || !text.includes('session.inventory')) return send(text, done);
        fail = false;
        if (failure === 'throws') throw new Error('injected');
        done(new Error('injected'));
      };
      bridge.addSocket(socket, { sessionListChanges: true });
      socket.on('message', raw => { bridge.handleMessage(socket, raw.toString()); });
      socket.on('close', () => bridge.removeSocket(socket));
    });
    const first = connected();
    transport = createTransport({ url: `ws://127.0.0.1:${wire.address().port}/cc?lists=changes`, logger: { warn() {} } });
    transport.on('chat-stream:frame', frame => { shown = frame.sessions; });
    transport.onReconnect(() => { void transport.call('chat-stream:get-state').then(state => { shown = state.sessions; }); });
    const until = async (check) => { for (let i = 0; i < 300 && !check(); i++) await new Promise(done => setTimeout(done, 10)); assert.ok(check()); };
    await first;
    bridge.broadcast('chat-stream:frame', current);
    await until(() => shown?.length === 1);
    current = list(row('a'), row('b'));
    fail = true;
    bridge.broadcast('chat-stream:frame', current);
    await until(() => shown?.length === 2);
    assert.equal(opened, 2, failure);
    transport.close();
  }
});
