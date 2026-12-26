'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const Module = require('node:module');
const os = require('node:os');
const path = require('node:path');

const endpoint = 'ws://127.0.0.1:7791';
const randomKey = () => crypto.randomBytes(32).toString('base64url');
const snapshot = { type: 'snapshot', events: [], sessions: [] };
const noSnapshot = { type: 'ready', snapshot: false };

class Socket extends EventEmitter {
  static OPEN = 1;
  readyState = 1;
  sent = [];
  send(raw) { this.sent.push(JSON.parse(raw)); }
  terminate() { this.readyState = 3; }
  receive(frame) { this.emit('message', JSON.stringify(frame)); }
  welcome() {
    this.emit('open');
    this.receive({ type: 'welcome', auth: { operator: {
      protocol_version: 2, scheme: 'hmac-sha256-v2',
      nonce: randomKey(), expires_at: Date.now() / 1000 + 60,
    } } });
    assert.equal(this.sent[0]?.type, 'hello');
    return this.sent[0];
  }
}

function fixture(t) {
  // Exercise the POSIX private-file reader in a real directory, including on
  // systems where the default temporary directory itself is a symlink.
  const dir = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'thread-operator-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  fs.chmodSync(dir, 0o700);
  const tokenPath = path.join(dir, 'credential');
  const chatStream = { url: endpoint, tokenPath };
  const credential = { client_kind: 'pentacle', credential_id: crypto.randomUUID(), proof_key: randomKey(), version: 2 };
  function write(file = tokenPath) {
    const envelope = 'pentacle-auth-v2:' + Buffer.from(JSON.stringify(credential)).toString('base64url');
    fs.writeFileSync(file, envelope, { mode: 0o600 });
  }
  write();

  const file = require.resolve('../main/chat_stream_client');
  const original = Module._load;
  const localFs = Object.create(fs);
  delete require.cache[file];
  Module._load = function (name, parent, isMain) {
    if (parent?.filename === file) {
      if (name === 'ws') return Socket;
      if (name === 'fs') return localFs;
      if (name === 'os') return { homedir: () => dir };
      if (name === './perf_telemetry') return { record() {} };
      if (name === './runtime_paths') return {
        runtimeDirectory: () => dir, desktopRuntimePath: () => path.join(dir, 'runtime.json'),
      };
    }
    return original.call(this, name, parent, isMain);
  };
  let client;
  try { client = require(file); } finally { Module._load = original; }
  t.after(() => client.destroy());
  const frames = [];
  function connect() {
    const previous = client._ws;
    client.init({ chatStream }, frame => frames.push(frame));
    assert.ok(client._ws instanceof Socket && client._ws !== previous);
    return client._ws;
  }
  function ready() {
    const ws = connect();
    assert.ok(ws.welcome().auth_v2);
    ws.receive(snapshot);
    assert.equal(client.connected, true);
    return ws;
  }
  // An older client offers no local authority, even after a valid handshake.
  const operator = () => client.localThreadOperator ? client.localThreadOperator() : null;
  function authorized() {
    const result = operator();
    assert.ok(result, 'ready local operator v2 connection must provide a thread identity');
    assert.deepEqual(Reflect.ownKeys(result), ['identity']);
    assert.match(result.identity, /^[0-9a-f]{64}$/);
    assert.ok(Object.isFrozen(result));
    return result;
  }
  return { client, frames, dir, tokenPath, chatStream, credential, localFs, write, connect, ready, operator, authorized };
}

const posix = { skip: process.platform === 'win32' && 'requires POSIX credential ownership and modes' };

test('only authenticated readiness grants an opaque, stable identity on the current socket', posix, t => {
  const f = fixture(t);
  const ws = f.connect();
  assert.equal(f.operator(), null);
  const hello = ws.welcome();
  assert.equal(hello.auth_v2?.credential_id, f.credential.credential_id);
  assert.equal(f.operator(), null);
  ws.receive(noSnapshot);
  assert.equal(f.operator(), null, 'unsolicited ready');
  ws.receive(snapshot);
  assert.equal(f.client.connected, true);
  const first = f.authorized();
  ws.receive(snapshot);
  assert.equal(f.operator(), first);
  const published = JSON.stringify([f.frames, f.client.snapshot()]);
  for (const value of [first.identity, f.tokenPath, f.credential.proof_key, hello.auth_v2.proof]) {
    assert.equal(published.includes(value), false);
  }
  ws.terminate();
  assert.equal(f.operator(), null, 'closed before close callback');
  ws.emit('close', 1001);
  assert.equal(f.client.snapshot().connected, true, 'restart grace keeps the general view');
  assert.equal(f.operator(), null);

  f.chatStream.snapshot = false;
  f.chatStream.url += '/';
  const next = f.connect();
  assert.equal(next.welcome().subscribe.snapshot, false);
  ws.receive(snapshot);
  assert.equal(f.operator(), null);
  next.receive(noSnapshot);
  const second = f.authorized();
  assert.notEqual(second, first);
  assert.equal(second.identity, first.identity);
  f.client.destroy();
  assert.equal(f.operator(), null);
});

test('replacing an open socket discards its authority and ignores its late messages', posix, t => {
  const f = fixture(t);
  const old = f.ready();
  const previous = f.authorized();
  const next = f.connect();
  assert.equal(f.operator(), null);
  next.welcome();
  old.receive(snapshot);
  assert.equal(f.operator(), null);
  next.receive(snapshot);
  old.receive({ type: 'auth.error' });
  const current = f.authorized();
  assert.notEqual(current, previous);
  assert.equal(current.identity, previous.identity);
  next.receive({ type: 'auth.error' });
  assert.equal(f.operator(), null);
});

test('a rejected hello, a v1 token or anonymous readiness grants no local authority', posix, t => {
  const f = fixture(t);
  const ws = f.connect();
  assert.ok(ws.welcome().auth_v2);
  ws.receive({ type: 'hello.error' });
  ws.receive(snapshot);
  assert.equal(f.operator(), null);
  for (const token of ['example-v1', '']) {
    fs.writeFileSync(f.tokenPath, token);
    const legacy = f.connect();
    assert.equal(legacy.welcome().auth_v2, undefined);
    legacy.receive(snapshot);
    assert.equal(f.client.connected, true);
    assert.equal(f.operator(), null);
  }
});

test('only a canonical loopback WebSocket endpoint can authorize local threads', posix, t => {
  const f = fixture(t);
  for (const url of [
    'ws://example.invalid:7791', 'ws://localhost:7791', 'ws://127.1:7791', 'ws://127.0.0.2:7791',
    'wss://127.0.0.1:7791', 'ws://127.0.0.1', 'ws://127.0.0.1:07791', 'ws://127.0.0.1:0',
    'ws://127.0.0.1:65536', 'ws://user@127.0.0.1:7791', endpoint + '/path', endpoint + '?q', endpoint + '#',
  ]) {
    f.chatStream.url = url;
    f.ready();
    assert.equal(f.operator(), null, url);
  }
});

test('identity binds the endpoint, explicit private path, credential ID and key used for hello', posix, t => {
  const f = fixture(t);
  f.ready();
  let previous = f.authorized();
  const other = path.join(f.dir, 'second');
  f.write(other);
  for (const change of [
    () => { f.chatStream.url = 'ws://127.0.0.1:7792'; },
    () => { f.chatStream.tokenPath = other; },
    () => { f.credential.credential_id = crypto.randomUUID(); f.write(other); },
    () => { f.credential.proof_key = randomKey(); f.write(other); },
  ]) {
    change();
    assert.equal(f.operator(), null);
    f.ready();
    const current = f.authorized();
    assert.notEqual(current.identity, previous.identity);
    previous = current;
  }
});

test('the example home path binds to its canonical file and ambiguous paths grant nothing', posix, t => {
  const f = fixture(t);
  f.ready();
  const original = f.authorized();
  f.chatStream.tokenPath = '~/credential';
  f.ready();
  assert.equal(f.authorized().identity, original.identity);
  f.chatStream.tokenPath = f.dir + '/./credential';
  f.ready();
  assert.equal(f.operator(), null);
  delete f.chatStream.tokenPath;
  f.client._readToken = () => '';
  const ws = f.connect();
  assert.equal(ws.welcome().auth_v2, undefined);
  ws.receive(snapshot);
  assert.equal(f.operator(), null);
});

test('rotation after hello cannot be adopted on first lookup', posix, t => {
  const f = fixture(t);
  const ws = f.connect();
  assert.ok(ws.welcome().auth_v2);
  f.credential.proof_key = randomKey();
  f.write();
  ws.receive(snapshot);
  assert.equal(f.client.connected, true);
  assert.equal(f.operator(), null);
});

for (const [reason, invalidate] of Object.entries({
  missing: f => fs.unlinkSync(f.tokenPath),
  permissions: f => fs.chmodSync(f.tokenPath, 0o640),
  directory: f => fs.chmodSync(f.dir, 0o755),
  owner: f => {
    f.localFs.fstatSync = fd => Object.assign(fs.fstatSync(fd), { uid: process.getuid() + 1 });
  },
  hardlink: f => fs.linkSync(f.tokenPath, path.join(f.dir, 'alias')),
  symlink: f => {
    const other = path.join(f.dir, 'target');
    fs.renameSync(f.tokenPath, other);
    fs.symlinkSync(other, f.tokenPath);
  },
})) {
  test('ready connection rechecks its private credential on every lookup: ' + reason, posix, t => {
    const f = fixture(t);
    f.ready();
    f.authorized();
    invalidate(f);
    assert.equal(f.operator(), null);
    assert.equal(f.client.connected, true);
  });
}

test('restoring the same private file requires another authenticated connection', posix, t => {
  const f = fixture(t);
  const ws = f.ready();
  const original = f.authorized();
  fs.chmodSync(f.tokenPath, 0o640);
  assert.equal(f.operator(), null);
  fs.chmodSync(f.tokenPath, 0o600);
  ws.receive(snapshot);
  assert.equal(f.operator(), null);
  f.ready();
  const renewed = f.authorized();
  assert.notEqual(renewed, original);
  assert.equal(renewed.identity, original.identity);
});

test('a hard link at hello disqualifies that connection even after removal', posix, t => {
  const f = fixture(t);
  const alias = path.join(f.dir, 'alias');
  fs.linkSync(f.tokenPath, alias);
  f.ready();
  fs.unlinkSync(alias);
  assert.equal(f.operator(), null);
});

test('a directory owner change revokes local authority without interrupting Chat', posix, t => {
  const f = fixture(t);
  f.ready();
  f.authorized();
  f.localFs.statSync = file => Object.assign(fs.statSync(file), { uid: process.getuid() + 1 });
  assert.equal(f.operator(), null);
  assert.equal(f.client.connected, true);
});
