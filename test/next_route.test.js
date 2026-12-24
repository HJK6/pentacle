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

test('scripts are compressed when offered and cost nothing again while unchanged', async () => {
  const zlib = require('node:zlib');
  const source = 'const row = "fixture";\n'.repeat(500);
  const frozen = { files: new Map([['next/bundle.js', Buffer.from(source)]]) };
  const get = async (headers, files = frozen) => {
    const response = { writeHead(status, out) { this.status = status; this.headers = out; return this; }, end(body) { this.body = body; return this; } };
    await serveStatic(response, '/next/bundle.js', {}, files, headers);
    return response;
  };
  const plain = await get({});
  assert.equal(plain.headers['content-encoding'], undefined);
  assert.equal(String(plain.body), source);
  for (const [coding, unpack] of [['br', zlib.brotliDecompressSync], ['gzip', zlib.gunzipSync]]) {
    const packed = await get({ 'accept-encoding': coding });
    assert.equal(packed.headers['content-encoding'], coding);
    assert.ok(packed.body.length < source.length / 10);
    assert.equal(String(unpack(packed.body)), source);
    assert.equal(packed.headers.etag, plain.headers.etag);
  }
  const again = await get({ 'accept-encoding': 'br', 'if-none-match': plain.headers.etag });
  assert.deepEqual([again.status, again.body], [304, undefined]);
  const changed = await get({ 'if-none-match': plain.headers.etag }, { files: new Map([['next/bundle.js', Buffer.from(source + '//')]]) });
  assert.equal(changed.status, 200);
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
      for (const route of ['/', '/next', '/next/', '/legacy', '/legacy/']) {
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
      ['/next', '/'], ['/next/', '/'],
      ['/next/?lane=fixture', '/?lane=fixture'],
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
    for (const [dashboard, resource] of [['design', 'board']]) {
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
    // Design is the only bundled dashboard; no other dashboard has an address.
    for (const route of ['/next/forge', '/next/embed/forge', '/designs/']) assert.equal((await request(route)).status, 404, route);
    const bundle = await read('/next/bundle.js', 'text/javascript');
    assert.doesNotMatch(bundle, /\/legacy\/|\/asset-popout\.html|\/fixture\.html/);
    await read('/next/style.css', 'text/css');

    assert.doesNotMatch(shell, /session-list|legacy|web\.html/);
    for (const route of ['/legacy', '/legacy/', '/legacy?context=fixture', '/web.html',
      '/fixture.html', '/bundle.js', '/bundle.js.map', '/styles.css', '/asset-popout.html',
      '/asset-popout.bundle.js', '/asset-popout.bundle.js.map', '/chat_popout.css']) {
      const response = await request(route);
      assert.equal(response.status, 404, route);
      await response.text();
    }
    const manifest = JSON.parse(await read('/manifest.webmanifest', 'application/manifest+json'));
    assert.equal(manifest.start_url, '/');
    for (const icon of manifest.icons) await read('/' + icon.src, 'image/png');
  });
}

test('production dist contains no old shell or test fixture', () => {
  const { OUT } = require('../scripts/build-web');
  const extras = fs.readdirSync(OUT).filter(name =>
    !['assets', 'manifest.webmanifest', 'next', 'build-commit.json'].includes(name));
  assert.deepEqual(extras, []);
});

// The app's page for one catalog board. Boards are made up; the daemon's catalog read is stubbed.
test('the dashboard embed page and its entry route answer only the operator, for a visible adapter with no actions', async t => {
  const { operator, general, origin, tailnetArgs, proxy, temp, writeProfile, request, withProfileHost } = require('./fixtures/identity_host.cjs');
  const cases = require('./fixtures/dashboard_catalog/catalog_cases.json');
  const client = require('../main/chat_stream_client');
  const web = { script: 'web/fixture-adapter.js', sha256: 'a'.repeat(64), css: 'web/fixture-adapter.css', css_sha256: 'b'.repeat(64) };
  const boards = [
    { id: 'fixture-adapter', name: 'Fixture Adapter', kind: 'web-adapter', web },
    { id: 'fixture-assets', name: 'Fixture Assets', kind: 'web-adapter', web, actions: ['assetGet'] },
    { id: 'fixture-hidden', name: 'Fixture Hidden', kind: 'web-adapter', web, visible: false },
    { id: 'fixture-hosted', name: 'Fixture Hosted', kind: 'hosted-view', hosted: { url: 'https://hosted.example.ts.net/' } },
  ];
  const catalog = { ...cases.valid[0].catalog, boards };
  const reads = [];
  const saved = { assetList: client.assetList, assetGet: client.assetGet };
  client.assetList = async args => { reads.push(['list', args]); return { type: 'asset.list.ok', assets: [{ content_type: 'dashboard-catalog', asset_id: 'dashboard-catalog', stream_id: 'fixture:catalog' }] }; };
  client.assetGet = async args => { reads.push(['get', args]); return { type: 'asset.get.ok', asset: { body: JSON.stringify(catalog) } }; };
  t.after(() => Object.assign(client, saved));
  const profile = writeProfile(temp(t), { dashboards: { catalogSpecId: 'fixture__dashboard_catalog' } });

  const pages = ['/next/embed/dashboard/fixture-adapter', '/next/embed/dashboard/fixture-adapter/a',
    '/next/embed/dashboard/fixture-adapter/a/b', '/next/embed/dashboard/fixture-adapter/a/b/c'];
  const refused = ['/next/embed/dashboard', '/next/embed/dashboard/', '/next/embed/dashboard/fixture-missing',
    '/next/embed/dashboard/fixture-hidden', '/next/embed/dashboard/fixture-hosted', '/next/embed/dashboard/fixture-assets',
    '/next/embed/dashboard/fixture-adapter/a/b/c/d', '/next/embed/dashboard/fixture-adapter/%61',
    '/next/embed/dashboard/fixture-adapter/a%2fb', '/next/embed/dashboard/fixture-adapter/', '/next/embed/dashboard/fixture-adapter?x=1',
    '/next/embed/dashboard/design', '/next//embed/dashboard/fixture-adapter', '/next/embed/dashboard/fixture-adapter/../fixture-adapter',
    '/next/dashboard-embed.html', '/next/./dashboard-embed.html', '/next/forge', '/next/embed/forge',
    '/api/dashboard-embed/fixture-missing', '/api/dashboard-embed/fixture-hidden', '/api/dashboard-embed/fixture-hosted',
    '/api/dashboard-embed/fixture-assets', '/api/dashboard-embed/fixture-adapter/a', '/api/dashboard-embed/', '/api/dashboard-embed'];

  await withProfileHost(profile, tailnetArgs(operator, true), async host => {
    const get = (url, options = {}) => request(host.port, url, { headers: proxy(operator), ...options });
    for (const url of pages) {
      const page = await get(url);
      assert.equal(page.status, 200, url);
      assert.match(page.body.toString(), /\/next\/dashboard-embed\.bundle\.js/, url);
      assert.equal(page.headers['content-type'].split(';')[0], 'text/html', url);
    }
    const entry = await get('/api/dashboard-embed/fixture-adapter');
    assert.equal(entry.status, 200);
    assert.equal(entry.headers['cache-control'], 'no-store');
    const body = JSON.parse(entry.body.toString());
    assert.deepEqual(body.catalog.boards, [boards[0]], 'only the named board, with its script, style and hashes');
    assert.equal(body.catalog.catalog_version, catalog.catalog_version);
    assert.deepEqual(body.catalog.libs, catalog.libs);
    assert.deepEqual(reads.at(-2), ['list', { spec_id: 'fixture__dashboard_catalog' }]);
    for (const url of refused) assert.equal((await get(url)).status, 404, url);
    for (const method of ['POST', 'PUT', 'DELETE', 'HEAD']) {
      for (const url of [pages[0], '/api/dashboard-embed/fixture-adapter']) assert.equal((await get(url, { method })).status, 404, method + ' ' + url);
    }
    // A board that leaves the live catalog answers 404 at once.
    boards.shift();
    assert.equal((await get(pages[0])).status, 404);
    assert.equal((await get('/api/dashboard-embed/fixture-adapter')).status, 404);
    boards.unshift({ id: 'fixture-adapter', name: 'Fixture Adapter', kind: 'web-adapter', web });
    // No signed-in viewer: the host's sign-in answer comes first on every path, as for private files.
    for (const url of [pages[0], '/api/dashboard-embed/fixture-adapter']) {
      const denied = await request(host.port, url, { headers: { 'x-forwarded-proto': 'https', origin } });
      assert.equal(denied.status, 401, 'anonymous ' + url);
      assert.doesNotMatch(denied.body.toString(), /fixture|dashboard-embed/, 'and it says nothing about the route');
    }
  });
  // A signed-in viewer who is not the operator.
  await withProfileHost(profile, tailnetArgs(general), async host => {
    for (const url of [pages[0], '/api/dashboard-embed/fixture-adapter']) {
      assert.equal((await request(host.port, url, { headers: proxy(general) })).status, 404, url);
    }
  });
  // A token host never serves the page.
  const dir = temp(t), token = require('node:path').join(dir, 'token');
  fs.writeFileSync(token, 'fixture-token');
  await withProfileHost(profile, ['--token-file', token], async host => {
    for (const url of [pages[0], '/api/dashboard-embed/fixture-adapter']) assert.equal((await request(host.port, url)).status, 404, url);
  });
});
