'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const Module = require('node:module');

function fixture(t) {
  class Socket extends EventEmitter {
    static OPEN = 1;
    static instances = [];
    constructor() { super(); this.readyState = 1; this.sent = []; Socket.instances.push(this); }
    send(raw) { this.sent.push(JSON.parse(raw)); }
    ping() {}
    terminate() { this.readyState = 3; this.emit('close', 1006); }
  }
  const file = require.resolve('../main/chat_stream_client');
  const original = Module._load;
  delete require.cache[file];
  Module._load = function(name, parent, isMain) { return name === 'ws' ? Socket : original.call(this, name, parent, isMain); };
  let client;
  try { client = require(file); } finally { Module._load = original; }
  client._readToken = () => '';
  const frames = [];
  client.init({ chatStream: { url: 'fixture' } }, frame => frames.push(frame));
  t.after(() => client.destroy());
  const open = () => { const socket = Socket.instances.at(-1); socket.emit('open'); return socket; };
  const welcome = (socket, fields) => socket.emit('message', JSON.stringify({ type: 'welcome', ...fields }));
  return { client, Socket, frames, open, welcome };
}

test('welcome ranges classify before hello and publish the mismatch', t => {
  const rows = [
    [{min_protocol_version:3,max_protocol_version:3}, 'app_too_old'],
    [{min_protocol_version:1,max_protocol_version:1}, 'daemon_too_old'],
    [{min_protocol_version:2,max_protocol_version:2}, null],
    [{min_protocol_version:2,max_protocol_version:3}, null],
    [{}, null],
    [{min_protocol_version:2}, 'invalid'],
    [{max_protocol_version:2}, 'invalid'],
    [{min_protocol_version:2.5,max_protocol_version:3}, 'invalid'],
    [{min_protocol_version:2,max_protocol_version:'3'}, 'invalid'],
    [{min_protocol_version:3,max_protocol_version:2}, 'invalid'],
  ];
  for (const [range, outcome] of rows) {
    const f = fixture(t), ws = f.open();
    f.welcome(ws, range);
    if (!outcome) { assert.equal(ws.sent[0]?.type, 'hello', JSON.stringify(range)); }
    else {
      assert.equal(ws.sent.length, 0, JSON.stringify(range));
      assert.equal(ws.readyState, 3);
      const state = f.client.snapshot();
      assert.ok(state.state_version > 0);
      assert.equal(state.error === 'app_too_old' || state.error === 'daemon_too_old', outcome !== 'invalid');
      if (outcome !== 'invalid') { assert.equal(state.error, outcome); assert.equal(f.frames.at(-1).error, outcome); }
    }
    f.client.destroy();
  }
});

test('incompatible welcomes use capped retry delays; both successful handshake forms reset them', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  t.mock.method(Math, 'random', () => 0);
  const f = fixture(t);
  const mismatch = () => { const s = f.open(); f.welcome(s, { min_protocol_version:3, max_protocol_version:3 }); };
  const advance = delay => {
    const count = f.Socket.instances.length;
    t.mock.timers.tick(delay - 1); assert.equal(f.Socket.instances.length, count);
    t.mock.timers.tick(1); assert.equal(f.Socket.instances.length, count + 1);
  };
  for (const delay of [1000, 2000, 5000, 10000, 30000, 30000]) { mismatch(); advance(delay); }
  let s = f.open(); f.welcome(s, {});
  s.emit('message', JSON.stringify({type:'snapshot', sessions:[], events:[]}));
  assert.equal(f.client._reconnectAttempt, 0);
  f.client._connect(); mismatch(); advance(1000);
  s = f.open();
  const hello = f.client._helloPayload.bind(f.client);
  f.client._helloPayload = (...args) => ({ ...hello(...args), subscribe: { snapshot:false } });
  f.welcome(s, {}); s.emit('message', JSON.stringify({type:'ready', snapshot:false}));
  assert.equal(f.client._reconnectAttempt, 0);
  f.client._connect(); mismatch(); advance(1000);
});

test('a retry that closes before opening continues reconnecting after a failed handshake', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  t.mock.method(Math, 'random', () => 0);
  for (const failure of ['mismatch', 'malformed welcome']) {
    const f = fixture(t), first = f.open();
    if (failure === 'mismatch') f.welcome(first, {min_protocol_version:3, max_protocol_version:3});
    else first.emit('message', JSON.stringify({type:'not-welcome'}));
    const handshakeError = f.client.snapshot().error;
    t.mock.timers.tick(1000);
    assert.equal(f.Socket.instances.length, 2, failure);
    const refused = f.Socket.instances.at(-1);
    refused.emit('error', new Error('connection refused'));
    refused.emit('close', 1006);
    assert.equal(f.client.snapshot().error, handshakeError, `${failure}: handshake reason persists during a refused retry`);
    t.mock.timers.tick(2000);
    assert.equal(f.Socket.instances.length, 3, `${failure}: retry after refused socket`);
    f.client.destroy();
  }
});
