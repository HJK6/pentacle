'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const { once } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { PassThrough } = require('node:stream');
const WebSocket = require('ws');
const { main, createAuth } = require('../server');
const daemon = require('../main/chat_stream_client');

function signingKey() {
  const key = crypto.generateKeyPairSync('ec', { namedCurve: 'prime256v1' });
  const publicKey = key.publicKey.export({ format: 'der', type: 'spki' }).toString('base64url');
  return {
    publicKey,
    sign(origin, nonce) {
      const transcript = JSON.stringify(['pentacle-thread-pair-v1', origin, nonce, publicKey]);
      return crypto.sign('sha256', Buffer.from(transcript), {
        key: key.privateKey, dsaEncoding: 'ieee-p1363',
      }).toString('base64url');
    },
  };
}

// Use the real Web host and bridge, with only the authenticated daemon and
// foreground console supplied by the fixture. Never use the caller's profile.
async function start(t, login) {
  const dir = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'local-pair-'));
  const profile = path.join(dir, 'profile.js'), tokenPath = path.join(dir, 'fixture');
  const before = process.env.PENTACLE_CONFIG;
  const original = daemon.localThreadOperator;
  const operator = Object.freeze({ identity: 'a'.repeat(64) });
  const stdin = Object.assign(new PassThrough(), { isTTY: true });
  const stdout = Object.assign(new PassThrough(), { isTTY: true });
  const args = ['--port', '0'];
  let host;
  t.after(async () => {
    try { await host?.close(); } finally {
      stdin.destroy(); stdout.destroy();
      if (before === undefined) delete process.env.PENTACLE_CONFIG;
      else process.env.PENTACLE_CONFIG = before;
      if (original === undefined) delete daemon.localThreadOperator;
      else daemon.localThreadOperator = original;
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  fs.chmodSync(dir, 0o700);
  fs.writeFileSync(tokenPath, 'fixture', { mode: 0o600 });
  const chatStream = { url: 'ws://127.0.0.1:7791', tokenPath, hosts: ['local'] };
  fs.writeFileSync(profile, 'module.exports = ' + JSON.stringify({ chatStream, agents: {} }), { mode: 0o600 });
  process.env.PENTACLE_CONFIG = profile;
  t.mock.method(daemon, 'init', () => {});
  t.mock.method(daemon, 'destroy', () => {});
  daemon.localThreadOperator = () => operator;
  const headers = {};
  if (login) {
    const file = path.join(dir, 'login');
    fs.writeFileSync(file, 'fictional-login', { mode: 0o600 });
    args.push('--token-file', file);
    headers.cookie = createAuth('fictional-login').setCookieHeader().split(';')[0];
  }
  host = await main(args, { buildId: 'fixture' }, { stdin, stdout, env: {} });
  async function browser() {
    const socket = new WebSocket('ws://127.0.0.1:' + host.port + '/cc?lists=changes', {
      origin: host.url, headers,
    });
    await once(socket, 'open');
    let seq = 0;
    async function call(method, ...args) {
      const id = ++seq;
      socket.send(JSON.stringify({ id, method, args }));
      for (;;) {
        const [message] = await once(socket, 'message');
        const frame = JSON.parse(message);
        if (frame.id === id) return frame;
      }
    }
    return { call, socket };
  }
  return { browser, origin: host.url, stdin };
}

for (const login of [false, true]) {
  test('local Threads requires an independent paired browser on ' + (login ? 'token login' : 'plain loopback'),
    { timeout: 10000 }, async t => {
      const { browser, origin, stdin } = await start(t, login);
      const first = await browser(), other = await browser();
      assert.equal((await first.call('thread-scope:get')).result, null);
      const key = signingKey();
      const challenge = await first.call('thread-pair:challenge');
      assert.equal(challenge.result?.enroll, true, 'the private local Web host must offer pairing');
      assert.match(challenge.result.challenge, /^[0-9a-f]{64}$/);
      const proof = key.sign(origin, challenge.result.challenge);
      const pair = await first.call('thread-pair:prove', key.publicKey, proof, true);
      assert.match(pair.result.id, /^[0-9A-F]{32}$/);
      assert.equal((await first.call('thread-scope:get')).result, null);
      stdin.write('pair ' + pair.result.id + '\n');
      const next = (await first.call('thread-pair:challenge')).result;
      assert.equal(next.enroll, false);
      const signature = key.sign(origin, next.challenge);
      assert.equal((await other.call('thread-pair:prove', key.publicKey, signature, false)).result, null);
      assert.deepEqual((await first.call('thread-pair:prove', key.publicKey, signature, false)).result, { paired: true });
      const scope = (await first.call('thread-scope:get')).result;
      assert.match(scope.namespace, /^[0-9a-f]{64}$/);
      assert.equal((await other.call('thread-scope:get')).result, null);
      assert.equal((await other.call('thread-ledger:list', scope.namespace)).error.code, 'thread_unavailable');
      const revoked = once(first.socket, 'close');
      stdin.write('unpair\n');
      await revoked;
      assert.equal((await other.call('thread-scope:get')).result, null);
    });
}

const { createLocalThreadPairing } = require('../server/local_thread_pair');
const { runScopedThreadOperation } = require('../server/thread_scope');
const authority = '127.0.0.1:7795';
const origin = 'http://' + authority;

function privateProfile(t) {
  const dir = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'browser-profile-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  fs.chmodSync(dir, 0o700);
  const profilePath = path.join(dir, 'profile.js');
  fs.writeFileSync(profilePath, 'module.exports = {};', { mode: 0o600 });
  return profilePath;
}

function setup(t, { profilePath = privateProfile(t), tty = true, env = {} } = {}) {
  const stdin = Object.assign(new PassThrough(), { isTTY: tty });
  const stdout = Object.assign(new PassThrough(), { isTTY: tty });
  const model = { actor: { identity: 'c'.repeat(64) }, time: 0, log: '' };
  stdout.on('data', chunk => { model.log += chunk; });
  const pairing = createLocalThreadPairing({ profilePath, appRoot: path.resolve(__dirname, '..'),
    terminal: { stdin, stdout, env }, now: () => model.time,
    operator: () => model.actor, authorized: sender => !sender.closed });
  t.after(() => { pairing?.close(); stdin.destroy(); stdout.destroy(); });
  function connect(headers = {}, socket = {}, url = '/cc') {
    const sender = {}, event = { sender };
    const headersDistinct = { host: [authority], origin: [origin], ...headers };
    pairing.attach(sender, { url, headersDistinct, headers: { origin: headersDistinct.origin[0] },
      socket: { localPort: 7795, localAddress: '127.0.0.1', remoteAddress: '127.0.0.1', ...socket } },
    () => { sender.closed = true; });
    return { event, scope: () => pairing.get(event), challenge: () => pairing.challenge(event),
      prove: (key, issued) => pairing.prove(event, key.publicKey, key.sign(origin, issued.challenge), issued.enroll) };
  }
  async function command(line) {
    stdin.write(line + '\n');
    await new Promise(resolve => setImmediate(resolve));
  }
  return { model, pairing, connect, command, profilePath };
}

test('only the exact loopback upgrade can begin pairing', t => {
  const { connect } = setup(t);
  for (const headers of [{ host: ['example.invalid:7795'] }, { host: [authority, authority] },
    { origin: [] }, { origin: [origin, origin] }, { origin: ['http://localhost:7795'] },
    { forwarded: ['for=127.0.0.1'] }, { 'x-forwarded-host': [authority] }, { 'x-real-ip': ['127.0.0.1'] },
    { 'tailscale-user-login': ['fixture'] }, { via: ['proxy'] }]) {
    assert.equal(connect(headers).challenge(), null);
  }
  assert.equal(connect({}, { localPort: 7796 }).challenge(), null);
  assert.equal(connect({}, { remoteAddress: '192.0.2.2' }).challenge(), null);
  assert.equal(connect({}, {}, '/cc/other').challenge(), null);
  assert.equal(connect().challenge().enroll, true);
});

test('an attached, agent, remote or background terminal cannot enroll', t => {
  const profilePath = privateProfile(t);
  for (const key of ['TMUX', 'STY', 'TMUX_PANE', 'SSH_CONNECTION', 'SSH_TTY', 'SSH_CLIENT',
    'AGENT_ORCH_STREAM_ID', 'PENTACLE_STREAM_ID', 'AGENT_ORCH_INTERNAL_LEADER_STREAM_ID']) {
    assert.equal(setup(t, { profilePath, env: { [key]: 'present' } }).connect().challenge(), null);
  }
  assert.equal(setup(t, { profilePath, tty: false }).connect().challenge(), null);
});

test('confirmation selects the exact key once, regardless of request order', async t => {
  const { connect, command, model } = setup(t);
  const a = connect(), b = connect(), mine = signingKey(), other = signingKey();
  const issued = a.challenge();
  const ticket = a.prove(mine, issued);
  assert.equal(a.prove(mine, issued), null);
  const second = b.prove(other, b.challenge());
  assert.notEqual(second.id, ticket.id);
  await command('yes');
  await command('pair ' + ticket.id.slice(1));
  assert.equal(a.challenge().enroll, true);
  await command('pair ' + ticket.id);
  await command('pair ' + second.id);
  assert.equal(b.prove(other, b.challenge()), null);
  assert.equal(b.scope(), null);
  const proof = a.challenge();
  assert.deepEqual(a.prove(mine, proof), { paired: true });
  assert.equal(a.prove(mine, proof), null);
  const first = a.scope().namespace;
  assert.equal(model.log.includes(ticket.id), false);
  assert.equal(model.log.includes(first), false);
  await command('unpair');
  await command('pair ' + second.id);
  assert.equal(b.challenge().enroll, true);
  const fresh = b.prove(other, b.challenge());
  await command('pair ' + fresh.id);
  assert.deepEqual(b.prove(other, b.challenge()), { paired: true });
  assert.notEqual(b.scope().namespace, first);
  assert.equal(a.scope(), null);
});

test('enrollment and possession proofs expire and the sixth enrollment is refused', async t => {
  const { connect, command, model } = setup(t);
  const tab = connect(), key = signingKey();
  const stale = tab.challenge();
  model.time += 120000;
  assert.equal(tab.prove(key, stale), null);
  const ticket = tab.prove(key, tab.challenge());
  model.time += 120000;
  await command('pair ' + ticket.id);
  assert.equal(tab.challenge().enroll, true);
  for (let i = 0; i < 5; i++) assert.ok(tab.prove(key, tab.challenge()).id);
  assert.equal(tab.prove(key, tab.challenge()), null);
  model.time += 60000;
  assert.ok(tab.prove(key, tab.challenge()).id);
});

test('a background restart requires the same installation, credential and fresh socket proof', async t => {
  const f = setup(t), key = signingKey(), a = f.connect();
  const ticket = a.prove(key, a.challenge());
  await f.command('pair ' + ticket.id);
  assert.ok(a.prove(key, a.challenge()));
  const old = a.scope();
  const file = path.join(path.dirname(f.profilePath), 'thread-local-browser.v1.json');
  assert.equal(fs.statSync(file).mode & 0o777, 0o600);
  f.pairing.close();
  const restart = setup(t, { profilePath: f.profilePath, tty: false });
  const tab = restart.connect();
  assert.equal(tab.scope(), null);
  assert.ok(tab.prove(key, tab.challenge()));
  assert.deepEqual(tab.scope(), old);
  const copy = setup(t);
  fs.copyFileSync(file, path.join(path.dirname(copy.profilePath), path.basename(file)));
  assert.equal(copy.connect().challenge(), null);
  restart.model.actor = { identity: 'd'.repeat(64) };
  assert.equal(tab.scope(), null);
  assert.equal(tab.event.sender.closed, true);
  assert.equal(restart.connect().challenge(), null);
});

test('a revoked binding blocks late replies and retires idle sockets', async t => {
  const f = setup(t), key = signingKey(), a = f.connect();
  await f.command('pair ' + a.prove(key, a.challenge()).id);
  assert.ok(a.prove(key, a.challenge()));
  const { namespace } = a.scope();
  const { sender } = a.event;
  let release;
  const reply = runScopedThreadOperation({ authority: f.pairing, sender, namespace,
    operation: () => new Promise(resolve => { release = resolve; }) });
  await f.command('unpair');
  release('private response');
  await assert.rejects(reply, /scope unavailable/);
  assert.equal(f.pairing.isCurrent(sender, namespace), false);
  assert.equal(sender.closed, true);
});

test('changed daemon socket, unsafe files and aliases fail closed', async t => {
  const f = setup(t), key = signingKey(), a = f.connect();
  await f.command('pair ' + a.prove(key, a.challenge()).id);
  assert.ok(a.prove(key, a.challenge()));
  const pending = f.connect(), challenge = pending.challenge();
  f.model.actor = { ...f.model.actor };
  f.pairing.revalidate();
  assert.equal(a.event.sender.closed, true);
  assert.equal(pending.prove(key, challenge), null);
  const dir = path.dirname(f.profilePath), file = path.join(dir, 'thread-local-browser.v1.json');
  fs.chmodSync(file, 0o644);
  assert.equal(pending.challenge(), null);
  fs.chmodSync(file, 0o600);
  fs.linkSync(file, file + '.link');
  assert.equal(pending.challenge(), null);
  fs.unlinkSync(file);
  fs.symlinkSync(file + '.link', file);
  assert.equal(pending.challenge(), null);
  await f.command('unpair');
  assert.equal(fs.lstatSync(file).isSymbolicLink(), true);
  fs.chmodSync(dir, 0o755);
  assert.equal(setup(t, { profilePath: f.profilePath }).pairing, null);
});

test('foreign, malformed and cross-origin signatures consume their challenges without enrolling', t => {
  const f = setup(t), tab = f.connect(), key = signingKey(), other = signingKey();
  const challenge = tab.challenge();
  assert.equal(f.pairing.prove(tab.event, key.publicKey, other.sign(origin, challenge.challenge), true), null);
  assert.equal(tab.prove(key, challenge), null);
  const next = tab.challenge();
  assert.equal(f.pairing.prove(tab.event, key.publicKey, key.sign('http://127.0.0.1:7796', next.challenge), true), null);
  tab.challenge();
  assert.equal(f.pairing.prove(tab.event, null, 'bad signature', true), null);
  assert.equal(tab.scope(), null);
});

test('a malformed binding cannot be replaced through enrollment', t => {
  const f = setup(t);
  const file = path.join(path.dirname(f.profilePath), 'thread-local-browser.v1.json');
  fs.writeFileSync(file, '{"version":1,"version":1}', { mode: 0o600 });
  assert.equal(f.connect().challenge(), null);
  assert.equal(fs.readFileSync(file, 'utf8'), '{"version":1,"version":1}');
});
