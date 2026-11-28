'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { main, serveStatic } = require('../server/index');

test.before(async () => { await require('../scripts/build-web').build(); });

test('the served stylesheet is the token-checked source', () => {
  assert.deepEqual(fs.readFileSync(path.join(__dirname, '../renderer/dist/web/next/style.css')), fs.readFileSync(path.join(__dirname, '../renderer/next/style.css')));
});

test('next entry uses the frozen page and receives the injected configuration', () => {
  const frozen = { files: new Map([['next/index.html', Buffer.from('<head><!--PENTACLE_CONFIG--></head>')]]) };
  const response = { writeHead(status, headers) { this.status = status; this.headers = headers; return this; }, end(body) { this.body = String(body); return this; } };
  serveStatic(response, '/', { marker: 'next' }, frozen);
  assert.equal(response.status, 200);
  assert.match(response.body, /window\.__PENTACLE_CONFIG__=.*"marker":"next"/);
});

const identity = {
  'tailscale-user-login': 'tester@example.test',
  'x-forwarded-proto': 'https',
  'x-forwarded-for': 'fd7a:115c:a1e0::1234:5678',
};

for (const mode of ['loopback', 'token', 'identity']) {
  test(`default web routing in ${mode} mode`, async t => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'default-web-route-'));
    const profile = path.join(dir, 'profile.js');
    const token = path.join(dir, 'token');
    fs.writeFileSync(profile, "module.exports={appName:'RoutingFixture',agents:{},hosts:{local:{kind:'local'}}}");
    fs.writeFileSync(token, 'fixture-token');
    const auth = mode === 'identity'
      ? ['--auth', 'tailscale', '--allow-login', identity['tailscale-user-login'], '--origin', 'https://pentacle.example.ts.net']
      : mode === 'token' ? ['--token-file', token] : [];
    let host;
    t.after(async () => {
      await host?.close();
      fs.rmSync(dir, { recursive: true, force: true });
    });
    host = await main(['--profile', profile, '--port', '0', ...auth]);
    const base = `http://127.0.0.1:${host.port}`;
    const headers = {};
    const request = (route, options = {}) => fetch(new URL(route, base), { redirect: 'manual', headers, ...options });

    if (mode !== 'loopback') {
      for (const route of ['/', '/next', '/next/', '/legacy', '/legacy/', '/designs/']) {
        const denied = await request(route);
        assert.equal(denied.status, mode === 'token' ? 302 : 401, route);
        assert.equal(denied.headers.get('location'), mode === 'token' ? '/login' : null, route);
        await denied.text();
      }
    }
    if (mode === 'token') {
      const login = await request('/login', { method: 'POST', body: new URLSearchParams({ token: 'fixture-token' }) });
      assert.equal(login.status, 302);
      assert.equal(login.headers.get('location'), '/');
      headers.cookie = login.headers.get('set-cookie').split(';')[0];
    }
    if (mode === 'identity') Object.assign(headers, identity);

    for (const [from, to] of [
      ['/next', '/'], ['/next/', '/'], ['/legacy', '/legacy/'],
      ['/next/?lane=fixture', '/?lane=fixture'],
      ['/legacy?context=fixture', '/legacy/?context=fixture'],
      ['/designs', '/designs/'],
    ]) {
      const redirect = await request(from);
      assert.equal(redirect.status, 302, from);
      assert.equal(redirect.headers.get('location'), to, from);
    }

    async function read(route, type) {
      const response = await request(route);
      assert.equal(response.status, 200, route);
      assert.equal(response.headers.get('content-type').split(';')[0], type, route);
      return response.text();
    }
    const shell = await read('/', 'text/html');
    assert.match(shell, /src="\/next\/bundle\.js"/);
    assert.match(shell, /window\.__PENTACLE_CONFIG__=.*"appName":"RoutingFixture"/);
    for (const [dashboard, resource] of [['design', 'board'], ['forge', 'model']]) {
      for (const suffix of ['', `/project/${resource}`, `/project/${resource}/view`]) {
        assert.equal(await read(`/next/${dashboard}${suffix}`, 'text/html'), shell);
        const embed = `/next/embed/${dashboard}${suffix}`;
        if (mode === 'identity') {
          const page = await read(embed, 'text/html');
          assert.ok(page.includes(`/next/${dashboard}-embed.bundle.js`), embed);
        } else {
          assert.equal((await request(embed)).status, 404, embed);
        }
      }
    }
    await read('/next/bundle.js', 'text/javascript');
    await read('/next/style.css', 'text/css');
    assert.match(await read('/designs/', 'text/html'), /designs\.bundle\.js/);

    const legacy = await read('/legacy/', 'text/html');
    assert.match(legacy, /id="session-list"/);
    assert.match(legacy, /window\.__PENTACLE_CONFIG__=.*"appName":"RoutingFixture"/);
    const [, baseHref] = legacy.match(/<base href="([^"]+)">/);
    const legacyBase = new URL(baseHref, new URL('/legacy/', base));
    for (const [asset, type] of [
      ['bundle.js', 'text/javascript'],
      ['styles.css', 'text/css'],
      ['manifest.webmanifest', 'application/manifest+json'],
      [legacy.match(/rel="icon"[^>]*href="([^"]+)"/)[1], 'image/png'],
    ]) {
      assert.ok(legacy.includes(`"${asset}"`), asset);
      await read(new URL(asset, legacyBase), type);
    }
  });
}
