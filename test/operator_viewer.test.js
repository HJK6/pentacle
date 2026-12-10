'use strict';
// The identity gate's verified viewer (server/operator_viewer.js): only a viewer
// minted from verified identity headers is the operator.
const test = require('node:test');
const assert = require('node:assert/strict');
const { WebSocket } = require('ws');
const { createOperatorViewer } = require('../server/operator_viewer');
const { createTailscaleAuth, viewerForSocket } = require('../server/index.js');
const { operator, general, origin, tailnetArgs, proxy, temp, writeProfile, request, withProfileHost } = require('./fixtures/identity_host.cjs');

test('only a minted operator viewer is the operator', () => {
  const viewers = createOperatorViewer(operator);
  // A real host admits exactly one login; two are constructed here as defense in depth.
  const auth = createTailscaleAuth({ allowLogins: [operator, general], origin });
  const viewerFor = login => viewers.viewerFor({ socket: { remoteAddress: '127.0.0.1' }, rawHeaders: Object.entries(proxy(login)).flat() }, auth);
  assert.equal(viewers.isOperator(viewerFor(operator)), true);
  assert.equal(viewers.isOperator(viewerFor(general)), false);
  assert.equal(viewers.isOperator({ login: operator }), false, 'an unminted look-alike is not the operator');
  assert.equal(viewers.viewerFor({}, null), null);
  assert.equal(viewers.isOperator(null), false);
  assert.equal(createOperatorViewer(undefined).isOperator(viewerFor(operator)), false, 'no operator login, no operator');
});

test('one viewer per request', () => {
  const viewers = createOperatorViewer(operator);
  const auth = createTailscaleAuth({ allowLogins: [operator], origin });
  const req = { socket: { remoteAddress: '127.0.0.1' }, rawHeaders: Object.entries(proxy(operator)).flat() };
  assert.equal(viewers.viewerFor(req, auth), viewers.viewerFor(req, auth));
  assert.ok(Object.isFrozen(viewers.viewerFor(req, auth)));
});

test('the host gates invalid identity, keeps the login out of config and verifies upgraded sockets', async t => {
  const profile = writeProfile(temp(t), {});
  await withProfileHost(profile, tailnetArgs(operator, true), async host => {
    for (const invalid of [{ ...proxy(), 'x-forwarded-proto': 'http' }, { ...proxy(), 'x-forwarded-for': '127.0.0.1' },
      { ...proxy(), 'tailscale-user-login': [operator, operator] }]) {
      assert.equal((await request(host.port, '/api/config', { headers: invalid })).status, 401);
    }
    const config = (await request(host.port, '/api/config', { headers: proxy() })).body.toString();
    assert.ok(!config.includes(operator) && !config.includes('operatorLogin'));
    const serverSocket = new Promise(resolve => host.wss.once('connection', resolve));
    const ws = new WebSocket(`ws://127.0.0.1:${host.port}/cc`, { headers: proxy() });
    try {
      const connected = new Promise((resolve, reject) => { ws.once('open', resolve); ws.once('error', reject); });
      const [socket] = await Promise.all([serverSocket, connected]);
      const verified = viewerForSocket(socket);
      assert.equal(verified.login, operator);
      assert.equal(host.isOperator(verified), true);
    } finally { ws.terminate(); }
  });
});
