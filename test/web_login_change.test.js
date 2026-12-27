'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { setTimeout: delay } = require('node:timers/promises');
const { JSDOM } = require('jsdom');
const Socket = require('ws');
const { main, viewerForSocket } = require('../server');
const { installWebCc } = require('../renderer/web_cc');
const { mountComposer } = require('../renderer/next/composer');
const { createAccountDrafts } = require('../renderer/next/draft_records');

const origin = 'https://web.example.test';
const first = 'first@example.test', second = 'second@example.test';

async function until(condition, reason) {
  const deadline = Date.now() + 3000;
  while (!condition() && Date.now() < deadline) await delay(10);
  assert.ok(condition(), reason);
}

// Only the identity proxy and the final daemon destination are stand-ins.
// Exercise the served page's bridge, real upgrades, reconnect and host dispatch.
async function page(t, allow = [first, second], failFirst = false) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'web-login-'));
  const profile = path.join(dir, 'profile.js');
  const globals = { window: global.window, document: global.document, WebSocket: global.WebSocket };
  const home = process.env.HOME;
  const { window } = new JSDOM('<main id="app"></main>', { url: origin, pretendToBeVisual: true });
  const { document } = window;
  let server, transport, composer, login = first;
  t.after(async () => {
    composer?.dispose();
    transport?.close();
    await server?.close();
    window.close();
    Object.assign(global, globals);
    if (home === undefined) delete process.env.HOME; else process.env.HOME = home;
    fs.rmSync(dir, { recursive: true, force: true });
  });
  process.env.HOME = dir;
  fs.writeFileSync(profile, "module.exports={chatStream:{localHost:'fixture',hosts:['local']},features:{mic:false}};");
  const headers = () => ({ origin, 'x-forwarded-proto': 'https', 'x-forwarded-for': 'fd7a:115c:a1e0::1234:5678', 'tailscale-user-login': login });
  server = await main(['--profile', profile, '--port', '0', '--auth', 'tailscale',
    '--allow-login', allow.join(','), '--origin', origin], { buildId: 'fixture', files: new Map([['next/index.html', Buffer.from('<!--PENTACLE_CONFIG-->')]]) });
  const delivered = [], upgrades = [], completed = [];
  for (const method of ['chat-stream:send', 'chat-stream:upload-blob', 'chat-stream:outbound-commit']) {
    server.handlers[method].handler = ({ sender }) => {
      const [socket] = [...server.bridge.connections].find(([, entry]) => entry.sender === sender);
      delivered.push([method, viewerForSocket(socket).login]);
      return { ok: true };
    };
  }
  class ProxySocket extends Socket {
    constructor(url, protocols) {
      const target = new URL(url);
      if (failFirst && !upgrades.length) login = 'unlisted@example.test';
      upgrades.push(login);
      super('ws://127.0.0.1:' + server.port + target.pathname + target.search, protocols || [], { headers: headers() });
      const who = login;
      if (failFirst) login = first;
      this.once('close', () => completed.push(who));
    }
  }
  Object.assign(global, { window, document, WebSocket: ProxySocket });
  window.WebSocket = ProxySocket;
  const response = await fetch('http://127.0.0.1:' + server.port, { headers: headers() });
  const html = await response.text();
  window.__PENTACLE_CONFIG__ = JSON.parse(html.match(/window\.__PENTACLE_CONFIG__=(.*?);<\/script>/)[1]);
  transport = installWebCc();
  const cc = window.cc;
  let replacement;
  cc.onReconnect(({ epoch }) => { replacement = epoch; });
  if (failFirst) {
    await cc.getBuild().catch(() => {});
    await until(() => cc.webConnectionState().open, 'replacement connection');
  } else await cc.getBuild();
  const app = document.getElementById('app'), drafts = createAccountDrafts();
  composer = mountComposer({ host: app, env: window, cc, drafts, streamId: 'local:chat',
    chatStore: { sendTurn: (_stream, text) => cc.chatSend('local', 'chat', text) } });
  const input = app.querySelector('textarea');
  input.value = 'private draft';
  input.dispatchEvent(new window.Event('input'));
  const covered = () => [document.body, app].some(node => window.getComputedStyle(node).display === 'none');
  const focus = () => window.dispatchEvent(new window.Event('focus'));
  function hide(hidden) {
    Object.defineProperties(document, {
      hidden: { configurable: true, value: hidden },
      visibilityState: { configurable: true, value: hidden ? 'hidden' : 'visible' },
    });
    document.dispatchEvent(new window.Event('visibilitychange'));
  }
  return { app, input, cc, drafts, transport, delivered, upgrades, completed, covered, focus, hide, replacement, bridge: server.bridge,
    login: value => { login = value; }, blur: () => window.dispatchEvent(new window.Event('blur')) };
}

test('a second allowed login cannot see the open composer on focus, and its writer gets it back', { timeout: 10000 }, async t => {
  const p = await page(t);
  p.drafts.get('local:chat').pictures.restore([{ key: 'sample' }]);
  const image = () => p.app.querySelector('[data-attachment-id]');
  assert.ok(image());
  p.blur();
  assert.equal(p.covered(), false, 'working beside another window keeps the page visible');
  p.login(second);
  p.focus();
  await until(() => p.covered() && document.querySelector('a[target="_blank"]'), 'the first draft and picture are still visible under a different login');
  const fresh = document.querySelector('a[target="_blank"]');
  assert.equal(fresh?.href, origin + '/');
  p.login(first);
  p.focus();
  await until(() => !p.covered(), 'the original viewer should recover the same page');
  assert.equal(p.input.value, 'private draft');
  assert.ok(image());
  assert.deepEqual(p.delivered, []);
});

test('an offline send waits through a different viewer reconnect and leaves once for its writer', { timeout: 10000 }, async t => {
  const p = await page(t);
  const dropped = new Promise(resolve => p.cc.onDisconnect(resolve));
  p.transport.socket.terminate();
  await dropped;
  p.login(second);
  const send = p.cc.chatSendCorrelated('local', 'chat', 'waiting', 'request', 'turn');
  send.catch(() => {});
  await until(() => p.delivered.length || (p.completed.includes(second) && p.covered()), 'second connection');
  assert.deepEqual(p.delivered, [], 'reconnect flushed the old message under another viewer');
  p.login(first);
  p.focus();
  assert.equal((await send).ok, true);
  assert.deepEqual(p.delivered, [['chat-stream:send', first]]);
});

test('a still-open socket cannot submit words or pictures after a silent login change', { timeout: 10000 }, async t => {
  const p = await page(t);
  p.login(second);
  const requests = Promise.all([p.cc.chatSend('local', 'chat', 'waiting'),
    p.cc.chatUploadBlob({ name: 'picture' }), p.cc.chatOutboundCommit({ text: 'waiting' })]);
  requests.catch(() => {});
  await until(() => p.covered() || p.delivered.length, 'send must check the current login');
  assert.deepEqual(p.delivered, [], 'the old socket sent without a fresh identity check');
  p.login(first);
  p.focus();
  await requests;
  assert.deepEqual(p.delivered, ['send', 'upload-blob', 'outbound-commit'].map(name => ['chat-stream:' + name, first]));
});

test('hidden pages stay covered through failed verification and recover on a verified focus', { timeout: 10000 }, async t => {
  const p = await page(t);
  p.hide(true);
  assert.ok(p.covered());
  p.login('unlisted@example.test');
  p.hide(false);
  assert.ok(p.covered(), 'no flash of the previous draft');
  await until(() => p.completed.includes('unlisted@example.test'), 'returning to the page needs a fresh check');
  assert.ok(p.covered());
  p.login(first);
  p.focus();
  await until(() => !p.covered(), 'verified original viewer');
});

test('one allowed login keeps its existing window and send behavior', { timeout: 10000 }, async t => {
  const p = await page(t, [first]);
  p.hide(true);
  assert.equal(p.covered(), false);
  p.hide(false);
  p.focus();
  await p.cc.chatSend('local', 'chat', 'ordinary message');
  assert.deepEqual(p.upgrades, [first]);
  assert.equal(p.transport.socket.protocol, '');
  assert.deepEqual(p.delivered, [['chat-stream:send', first]]);
});

test('an unversioned client can still use a single login but cannot flush to a shared host', { timeout: 10000 }, async t => {
  for (const shared of [false, true]) await t.test(shared ? 'shared' : 'single', async t => {
    await page(t, shared ? [first, second] : [first]);
    const legacy = new WebSocket('wss://web.example.test/cc?lists=changes');
    t.after(() => legacy.close());
    const result = await new Promise((resolve, reject) => {
      legacy.once('unexpected-response', (_req, res) => {
        res.resume();
        resolve(res.statusCode);
      });
      legacy.once('open', () => legacy.send(JSON.stringify({ id: 1, method: 'get-build', args: [] })));
      legacy.once('message', data => resolve(JSON.parse(data).result?.buildId));
      legacy.once('error', reject);
    });
    assert.equal(result, shared ? 403 : 'fixture');
  });
});

test('a failed first upgrade announces its replacement for a fresh startup snapshot', { timeout: 10000 }, async t => {
  const p = await page(t, [first, second], true);
  assert.equal(p.replacement, 2);
});

test('a hidden reconnect keeps the inventory base for the next visible change', { timeout: 10000 }, async t => {
  const p = await page(t);
  const previous = p.transport.socket;
  const frames = [];
  p.cc.onChatStreamFrame(frame => frames.push(frame));
  p.hide(true);
  previous.terminate();
  await until(() => p.transport.socket !== previous && p.transport.socket.readyState === Socket.OPEN, 'reconnect');
  const current = p.transport.socket;
  const broadcast = title => p.bridge.broadcast('chat-stream:frame', {
    type: 'session.inventory', sessions: [{ stream_id: 'local:chat', title }],
  });
  const received = new Promise(resolve => current.on('message', raw => {
    if (JSON.parse(raw).event === 'chat-stream:frame') resolve();
  }));
  broadcast('before');
  await received;
  assert.ok(p.covered());
  assert.equal(frames.length, 0);
  p.hide(false);
  await until(() => !p.covered(), 'verification');
  broadcast('after');
  await until(() => frames.length || current.readyState !== Socket.OPEN, 'inventory change');
  assert.equal(current.readyState, Socket.OPEN);
  assert.equal(frames[0].sessions[0].title, 'after');
});
