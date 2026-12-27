'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { webcrypto } = require('node:crypto');
const { JSDOM } = require('jsdom');
const { fakeIndexedDB } = require('./helpers/thread_indexed_db');
const { buildCc, createTransport } = require('../renderer/web_cc');
const { createThreadPopover } = require('../renderer/next/thread_popover');

const origin = 'http://127.0.0.1:7823';
const id = 'AB012345'.repeat(4);
const namespace = 'c'.repeat(64);

function browser(t) {
  const { window: env } = new JSDOM('<div class="popover threads-popover"></div>', { url: origin });
  const host = env.document.querySelector('.popover');
  const db = fakeIndexedDB(), stores = [];
  Object.defineProperties(env, {
    crypto: { value: webcrypto, configurable: true },
    isSecureContext: { value: true, configurable: true },
    indexedDB: { value: { open(name, ...args) { stores.push(name); return db.open(name, ...args); } }, configurable: true },
  });
  const calls = [];
  const transport = {
    connectionState: { open: true, epoch: 1 },
    enrollment: true,
    paired: false,
    challenge: 'a'.repeat(64),
    on() {}, fire() {},
    async call(method, ...args) {
      calls.push([method, ...args]);
      if (method === 'thread-scope:get') return this.paired ? { namespace } : null;
      if (method === 'thread-pair:challenge') return { challenge: this.challenge, enroll: this.enrollment };
      if (method === 'thread-pair:prove') {
        if (this.enrollment) return args[2] === true ? { id } : null;
        this.paired = true;
        return { paired: true };
      }
      throw new Error('Unexpected thread request');
    },
  };
  const connect = () => buildCc(transport, { env });
  let control;
  t.after(() => { control?.destroy(); env.close(); });
  async function open() {
    const mount = createThreadPopover(connect());
    await new Promise(resolve => {
      const observer = new env.MutationObserver(() => {
        if (!host.textContent || host.textContent.includes('Loading threads')) return;
        observer.disconnect();
        resolve();
      });
      observer.observe(host, { childList: true, subtree: true });
      control = mount(host, { env, initialThreadId: null });
    });
    return control;
  }
  return { host, env, transport, calls, stores, connect, open };
}

async function checkProof(call, challenge, enroll) {
  const [method, publicKey, signature, requestEnrollment] = call;
  assert.equal(method, 'thread-pair:prove');
  assert.equal(call.length, 4);
  assert.equal(requestEnrollment, enroll);
  assert.match(publicKey, /^[A-Za-z0-9_-]+$/);
  assert.match(signature, /^[A-Za-z0-9_-]{86}$/);
  const key = await webcrypto.subtle.importKey('spki', Buffer.from(publicKey, 'base64url'),
    { name: 'ECDSA', namedCurve: 'P-256' }, false, ['verify']);
  const message = JSON.stringify(['pentacle-thread-pair-v1', origin, challenge, publicKey]);
  assert.equal(await webcrypto.subtle.verify({ name: 'ECDSA', hash: 'SHA-256' }, key,
    Buffer.from(signature, 'base64url'), Buffer.from(message)), true);
  return publicKey;
}

test('opening unpaired Threads shows the exact terminal command without reading drafts', { timeout: 5000 }, async t => {
  const { host, open, calls, stores, transport } = browser(t);
  const control = await open();
  assert.equal(host.querySelector('[data-thread-pair-command]')?.textContent, 'pair ' + id, host.textContent);
  assert.match(host.textContent, /terminal/i);
  assert.match(host.textContent, /reopen Threads/i);
  assert.equal(control.getNamespace(), undefined);
  assert.deepEqual(calls.slice(0, 2), [['thread-scope:get'], ['thread-pair:challenge']]);
  assert.equal(calls.length, 3);
  await checkProof(calls[2], transport.challenge, true);
  assert.equal(stores.includes('pentacle-thread-drafts-v1'), false);
  control.destroy();
  assert.equal(host.textContent.includes(id), false);
});

test('a fresh connection proves the saved browser key once across simultaneous scope reads', { timeout: 5000 }, async t => {
  const { connect, open, transport, calls } = browser(t);
  (await open()).destroy();
  const enrollment = calls.find(([method]) => method === 'thread-pair:prove');
  assert.ok(enrollment, 'the first opening must enroll a browser key');
  transport.enrollment = false;
  transport.challenge = 'b'.repeat(64);
  transport.connectionState = { open: true, epoch: 2 };
  calls.length = 0;
  const cc = connect();
  const scope = { namespace, connectionGeneration: '2' };
  assert.deepEqual(await Promise.all([cc.threadScopeGet(), cc.threadScopeGet()]), [scope, scope]);
  assert.deepEqual(calls[0], ['thread-scope:get']);
  assert.equal(calls.filter(([method]) => method === 'thread-pair:challenge').length, 1);
  const proofs = calls.filter(([method]) => method === 'thread-pair:prove');
  assert.equal(proofs.length, 1);
  assert.equal(await checkProof(proofs[0], transport.challenge, false), enrollment[1]);
  assert.deepEqual(calls.at(-1), ['thread-scope:get']);
});

test('pairing calls made while disconnected are never sent on the next open', async t => {
  const previous = global.WebSocket;
  const sent = [];
  class Socket {
    static OPEN = 1;
    readyState = 0;
    addEventListener(event, listener) { this[event + 'Listener'] = listener; }
    send(frame) { sent.push(JSON.parse(frame).method); }
    close() { this.readyState = 3; this.closeListener(); }
  }
  global.WebSocket = Socket;
  const transport = createTransport({ url: 'ws://127.0.0.1:7823/cc' });
  t.after(() => { global.WebSocket = previous; });
  const outcomes = Promise.allSettled([transport.call('thread-pair:challenge'),
    transport.call('thread-pair:prove', 'fixture-key', 'fixture-signature', false)]);
  transport.socket.readyState = Socket.OPEN;
  transport.socket.openListener();
  transport.close();
  assert.deepEqual(sent, []);
  assert.deepEqual((await outcomes).map(result => result.reason?.code), ['disconnected', 'disconnected']);
});

test('passive reads and automatic mounts cannot request enrollment or open draft storage', async t => {
  const { connect, stores, host, env, calls } = browser(t);
  const mount = createThreadPopover(connect());
  assert.equal(await mount.readBrowse(), null);
  for (const options of [{ allowPairing: false }, { initialThreadId: 'fixture' }, { switchFrom: 'fixture' }]) {
    const panel = mount(host, { env, ...options });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(host.textContent, 'Threads unavailable.');
    panel.destroy();
  }
  assert.deepEqual(stores, []);
  assert.equal(calls.some(([method]) => method === 'thread-pair:prove'), false);
});

test('existing scope, malformed scope and failed requests never start local proof', async t => {
  const { connect, transport, calls, stores } = browser(t);
  transport.paired = true;
  const cc = connect();
  assert.deepEqual(await cc.threadScopeGet(), { namespace, connectionGeneration: '1' });
  assert.deepEqual(calls, [['thread-scope:get']]);
  for (const result of [undefined, false, { namespace, extra: true }, { namespace: 'bad' }, new Error('offline')]) {
    const seen = [];
    transport.call = async method => {
      seen.push(method);
      if (result instanceof Error) throw result;
      return result;
    };
    assert.equal(await connect().threadScopeGet(), null);
    assert.deepEqual(seen, ['thread-scope:get']);
  }
  assert.deepEqual(stores, []);
});

test('local proof requires secure origin, matching socket, durable storage and WebCrypto', async t => {
  const { env, transport, calls } = browser(t);
  const base = { isSecureContext: true, location: env.location, crypto: env.crypto, indexedDB: env.indexedDB };
  const opening = { current: () => true, onPair() {} };
  for (const change of [{ isSecureContext: false }, { crypto: null }, { indexedDB: null },
    { location: new URL('http://localhost:7823') }, { location: new URL('https://fixture.invalid') },
    { indexedDB: { open() { throw new Error('Storage denied'); } } }]) {
    const cc = buildCc(transport, { env: { ...base, ...change } });
    assert.equal(await cc.threadScopeGet(opening), null);
  }
  transport.socket = { url: 'ws://127.0.0.1:7824/cc' };
  assert.equal(await buildCc(transport, { env }).threadScopeGet(opening), null);
  assert.equal(calls.some(([method]) => method === 'thread-pair:prove'), false);
});

test('invalid challenge, obsolete opening and lost epoch cannot authorize signatures', async t => {
  const { connect, transport, stores, calls } = browser(t);
  const challenge = transport.challenge;
  const valid = { challenge, enroll: true };
  for (const reply of [null, { challenge }, { challenge, enroll: 1 }, { ...valid, extra: 1 },
    { ...valid, challenge: challenge.toUpperCase() }, { ...valid, challenge: challenge.slice(1) }, valid]) {
    transport.call = async method => {
      calls.push([method]);
      if (method !== 'thread-pair:challenge') return null;
      if (reply === valid) transport.connectionState = { open: true, epoch: 2 };
      return reply;
    };
    assert.equal(await connect().threadScopeGet({ current: () => true, onPair() {} }), null);
  }
  assert.equal(await connect().threadScopeGet({ current: () => false, onPair() {} }), null);
  assert.deepEqual(stores, []);
  assert.equal(calls.some(([method]) => method === 'thread-pair:prove'), false);
});

test('signing uses a non-exportable key and a reconnect during signing drops the proof', async t => {
  const { env, connect, transport, calls } = browser(t);
  let signingKey;
  const subtle = webcrypto.subtle;
  Object.defineProperty(env, 'crypto', { value: { subtle: {
    generateKey: subtle.generateKey.bind(subtle), exportKey: subtle.exportKey.bind(subtle),
    async sign(algorithm, key, bytes) {
      signingKey = key;
      transport.connectionState = { open: true, epoch: 2 };
      return subtle.sign(algorithm, key, bytes);
    },
  } } });
  assert.equal(await connect().threadScopeGet({ current: () => true, onPair() {} }), null);
  assert.equal(signingKey?.extractable, false);
  assert.equal(signingKey.algorithm.namedCurve, 'P-256');
  assert.deepEqual(signingKey.usages, ['sign']);
  assert.deepEqual(calls, [['thread-scope:get'], ['thread-pair:challenge']]);
});

test('the pairing result alone grants no scope and only the exact public ID reaches the opening', async t => {
  const { connect, transport } = browser(t);
  const ids = [];
  const cc = connect();
  const original = transport.call.bind(transport);
  for (const result of [{ id: id.toLowerCase() }, { id: id.slice(1) }, { id, extra: true }, { paired: true, id },
    { paired: true }, { id }]) {
    transport.call = async (method, ...args) => method === 'thread-pair:prove' ? result : original(method, ...args);
    assert.equal(await cc.threadScopeGet({ current: () => true, onPair: value => ids.push(value) }), null);
  }
  assert.deepEqual(ids, [id]);
});

test('only verified local sockets identify their namespace on disconnect and 4003 revokes it', async t => {
  const { connect, transport, open } = browser(t);
  (await open()).destroy();
  transport.enrollment = false;
  let close;
  transport.onDisconnect = callback => { close = callback; };
  const events = [];
  const cc = connect();
  cc.onDisconnect(event => events.push(event));
  for (const [epoch, code] of [[2, 1006], [3, 4003]]) {
    transport.connectionState = { open: true, epoch };
    transport.paired = false;
    assert.deepEqual(await cc.threadScopeGet(), { namespace, connectionGeneration: String(epoch) });
    close({ epoch, code });
  }
  transport.connectionState = { open: true, epoch: 4 };
  assert.deepEqual(await cc.threadScopeGet(), { namespace, connectionGeneration: '4' });
  close({ epoch: 4, code: 4003 });
  assert.deepEqual(events, [{ epoch: 2, localNamespace: namespace, revoked: false },
    { epoch: 3, localNamespace: namespace, revoked: true }, { epoch: 4, revoked: true }]);
});

test('local disconnect hides native thread edits while keeping ordinary Chat drafts', () => {
  const { createAccountDrafts } = require('../renderer/next/draft_records');
  const drafts = createAccountDrafts();
  drafts.name(namespace);
  drafts.set('chat', { text: 'ordinary' });
  drafts.set('thread', { text: 'private' });
  drafts.suspendThreads(namespace, false, key => key === 'thread');
  assert.equal(drafts.get('chat').text, 'ordinary');
  assert.equal(drafts.get('thread'), undefined);
  drafts.name('b'.repeat(64));
  assert.equal(drafts.get('thread'), undefined);
  drafts.name(namespace);
  assert.equal(drafts.get('thread').text, 'private');
  drafts.suspendThreads(namespace, true, key => key === 'thread');
  drafts.name(namespace);
  assert.equal(drafts.get('thread'), undefined);
  assert.equal(drafts.get('chat').text, 'ordinary');
});

test('revocation discards only the retired namespace previews and failed edits, keeping persisted drafts', async t => {
  const { pagePictures } = require('../renderer/next/draft_records');
  const { createThreadDraftQueue } = require('../renderer/next/thread_draft_queue');
  const { env, connect } = browser(t);
  const mount = createThreadPopover(connect());
  const outbox = {
    async saveDraft() { throw new Error('offline'); },
    async readDraftSnapshot() { return { text: 'persisted' }; },
  };
  const queue = scope => createThreadDraftQueue({ namespace: scope, outbox });
  const other = 'd'.repeat(64);
  for (const scope of [namespace, other]) {
    pagePictures(env, scope, 'opening').restore([{ key: 'fixture' }]);
    await assert.rejects(queue(scope).save('thread', 'unsaved'), /offline/);
  }
  mount.disconnect(env, namespace, false);
  assert.equal((await queue(namespace).load('thread', outbox)).text, 'unsaved');
  assert.equal(pagePictures(env, namespace, 'opening').items.length, 1);
  mount.disconnect(env, namespace, true);
  assert.equal((await queue(namespace).load('thread', outbox)).text, 'persisted');
  assert.equal(pagePictures(env, namespace, 'opening').items.length, 0);
  assert.equal((await queue(other).load('thread', outbox)).text, 'unsaved');
  assert.equal(pagePictures(env, other, 'opening').items.length, 1);
  mount.disconnect(env, other, true);
});

test('the pairing command gives the foreground terminal deadline and cannot survive a closed popover', async t => {
  const { open, host } = browser(t);
  const panel = await open();
  assert.match(host.textContent, /within two minutes/i);
  assert.match(host.textContent, /foreground/i);
  panel.destroy();
  assert.equal(host.querySelector('[data-thread-pair-command]'), null);
});

test('the transport preserves ordinary disconnect events and forwards explicit revocation', t => {
  const previous = global.WebSocket;
  t.after(() => { global.WebSocket = previous; });
  const events = [];
  for (const code of [undefined, 1006, 4003]) {
    global.WebSocket = class {
      static OPEN = 1;
      readyState = 1;
      addEventListener(name, callback) { if (name === 'close') this.closed = callback; }
      close() { this.readyState = 3; this.closed({ code }); }
    };
    const socket = createTransport({ url: 'ws://127.0.0.1:7823/cc' });
    socket.onDisconnect(event => events.push(event));
    socket.close();
  }
  assert.deepEqual(events, [{ epoch: 1 }, { epoch: 1 }, { epoch: 1, code: 4003 }]);
});

test('revocation detaches the queue without cancelling a pending draft commit', async () => {
  const { createThreadDraftQueue } = require('../renderer/next/thread_draft_queue');
  let commit, saved;
  const outbox = { saveDraft(_id, text) {
    return new Promise(resolve => { commit = () => { saved = text; resolve(); }; });
  }, invalidate() {} };
  const queue = createThreadDraftQueue({ namespace, outbox });
  const save = queue.save('thread', 'pending');
  await new Promise(resolve => setImmediate(resolve));
  const close = queue.close();
  createThreadPopover({}).disconnect({}, namespace, true);
  commit();
  await Promise.all([save, close]);
  assert.equal(saved, 'pending');
});
