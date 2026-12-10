'use strict';
// Private server modules: profile-declared, operator-only, isolated (docs/dashboards_view.md#packaging-and-access).
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { operator, general, origin, tailnetArgs, proxy, temp, writeProfile, request, withProfileHost } = require('./fixtures/identity_host.cjs');

const CALLS = Symbol.for('pentacle.test.privateModuleCalls');
const calls = () => globalThis[CALLS] || (globalThis[CALLS] = []);

function writeModules(root) {
  const fixture = path.join(root, 'fixture-module.cjs');
  fs.writeFileSync(fixture, `module.exports.create = ({ options }) => (req, res, subpath) => {
    globalThis[Symbol.for('pentacle.test.privateModuleCalls')].push([options.tag, req.method, subpath]);
    res.writeHead(200, { 'content-type': 'text/plain' }).end(options.tag + ':' + subpath);
  };\n`);
  const boom = path.join(root, 'boom-module.cjs');
  fs.writeFileSync(boom, 'module.exports.create = () => async () => { throw new Error("boom"); };\n');
  return { fixture, boom, missing: path.join(root, 'absent-module.cjs') };
}

function profileFor(root, modules) {
  return writeProfile(root, { dashboards: { serverModules: [
    { id: 'fixture', path: modules.fixture, options: { tag: 'fixture-option-value' }, methods: ['GET', 'HEAD', 'POST'] },
    { id: 'boom', path: modules.boom, options: {} },
    { id: 'absent', path: modules.missing, options: {} },
  ] } });
}

const operatorGet = (port, url, extra = {}) => request(port, url, { headers: { ...proxy(operator), ...extra } });

test('RED: the operator reaches a profile-declared module; a throw or a missing module answers 503 for its id only', async t => {
  const root = temp(t), modules = writeModules(root);
  await withProfileHost(profileFor(root, modules), tailnetArgs(operator, true), async ({ port }) => {
    calls().length = 0;
    const ok = await operatorGet(port, '/dashboards/private-api/fixture/x?y=1');
    assert.equal(ok.status, 200);
    assert.equal(ok.body.toString(), 'fixture-option-value:x');
    assert.equal(ok.headers['cache-control'], 'private, no-store');
    assert.equal((await operatorGet(port, '/dashboards/private-api/boom/x')).status, 503);
    assert.equal((await operatorGet(port, '/dashboards/private-api/absent/x')).status, 503);
    assert.equal((await operatorGet(port, '/dashboards/private-api/fixture/')).status, 200, 'the module root is allowed');
    assert.deepEqual(calls().map(call => call[2]), ['x', '']);
  });
});

test('RED: methods and Origin are enforced before a module runs', async t => {
  const root = temp(t), modules = writeModules(root);
  await withProfileHost(profileFor(root, modules), tailnetArgs(operator, true), async ({ port }) => {
    calls().length = 0;
    const post = headers => request(port, '/dashboards/private-api/fixture/write', { method: 'POST', headers: { ...proxy(operator), ...headers } });
    assert.equal((await post({ origin: 'https://elsewhere.example.test' })).status, 403);
    const noOrigin = { ...proxy(operator) }; delete noOrigin.origin;
    assert.equal((await request(port, '/dashboards/private-api/fixture/write', { method: 'POST', headers: noOrigin })).status, 403);
    assert.equal((await request(port, '/dashboards/private-api/fixture/write', { method: 'PUT', headers: proxy(operator) })).status, 405);
    assert.equal((await request(port, '/dashboards/private-api/boom/write', { method: 'POST', headers: proxy(operator) })).status, 405);
    assert.equal((await post({ origin })).status, 200);
    assert.deepEqual(calls().map(call => call[1]), ['POST']);
  });
});

test('RED: serverModules never reaches the browser config', async t => {
  const root = temp(t), modules = writeModules(root);
  await withProfileHost(profileFor(root, modules), tailnetArgs(operator, true), async ({ port }) => {
    for (const url of ['/api/config', '/']) {
      const body = (await operatorGet(port, url)).body.toString();
      for (const secret of ['serverModules', modules.fixture, 'fixture-option-value', 'boom-module']) {
        assert.equal(body.includes(secret), false, `${url} exposed ${secret}`);
      }
    }
  });
});

test('RED: a verified non-operator viewer is refused and the module never runs', async t => {
  const { createOperatorViewer } = require('../server/operator_viewer');
  const { createTailscaleAuth } = require('../server/index.js');
  const { createPrivateModules } = require('../server/private_modules');
  const root = temp(t), modules = writeModules(root);
  // A real host admits exactly one login; two are constructed here as defense in depth.
  const auth = createTailscaleAuth({ allowLogins: [operator, general], origin });
  const viewers = createOperatorViewer(operator);
  const viewerFor = login => viewers.viewerFor({ socket: { remoteAddress: '127.0.0.1' }, rawHeaders: Object.entries(proxy(login)).flat() }, auth);
  const route = createPrivateModules({ entries: [{ id: 'fixture', path: modules.fixture, options: { tag: 't' } }],
    enabled: true, isOperator: viewers.isOperator, originAllowed: () => true });
  const reply = () => {
    const res = { headersSent: false, status: 0, headers: {}, body: '',
      setHeader(k, v) { this.headers[k.toLowerCase()] = v; },
      writeHead(status, headers = {}) { this.status = status; Object.assign(this.headers, headers); this.headersSent = true; return this; },
      end(body = '') { this.body += body; this.finished = true; return this; }, on() {}, destroy() { this.destroyed = true; } };
    return res;
  };
  calls().length = 0;
  const raw = '/dashboards/private-api/fixture/x';
  const req = { method: 'GET', url: raw, headers: proxy(general), on() {} };
  const refused = reply();
  await route.handle(req, refused, raw, viewerFor(general));
  assert.equal(refused.status, 403);
  const forgedObject = reply();
  await route.handle(req, forgedObject, raw, { login: operator });
  assert.equal(forgedObject.status, 403, 'an unminted viewer object is not the operator');
  assert.deepEqual(calls(), []);
  const ok = reply();
  await route.handle({ ...req, headers: proxy(operator) }, ok, raw, viewerFor(operator));
  assert.equal(ok.status, 200);
});

test('paired controls: traversal and an inactive hook answer 404 without running the module', async t => {
  const root = temp(t), modules = writeModules(root), profile = profileFor(root, modules);
  await withProfileHost(profile, tailnetArgs(operator, true), async ({ port }) => {
    calls().length = 0;
    assert.equal((await operatorGet(port, '/dashboards/private-api/fixture/ok')).status, 200, 'control: the hook is wired');
    for (const url of ['/dashboards/private-api/fixture/%2e%2e/x', '/dashboards/private-api/fixture/%2E%2E%2Fx',
      '/dashboards/private-api/fixture/%252e%252e/x', '/dashboards/private-api/fixture/a//b',
      '/dashboards/private-api/fixture/../x', '/dashboards/private-api/fixture/a%5cb', '/dashboards/private-api/fixture/a%00',
      '/dashboards/private-api/fixture/a\\b', '/dashboards/private-api/Fixture/x', '/dashboards/private-api/nope/x',
      '/x/../dashboards/private-api/fixture/x']) {
      assert.equal((await operatorGet(port, url)).status, 404, url);
    }
    assert.deepEqual(calls().map(call => call[2]), ['ok']);
  });
  await withProfileHost(profile, tailnetArgs(operator, false), async ({ port }) => {
    calls().length = 0;
    assert.equal((await operatorGet(port, '/dashboards/private-api/fixture/x')).status, 404);
    assert.deepEqual(calls(), []);
  });
});

test('guard: forged and missing identities get 401 on private files, private modules and former personal routes', async t => {
  const root = temp(t), modules = writeModules(root);
  await withProfileHost(profileFor(root, modules), tailnetArgs(operator, true), async ({ port }) => {
    calls().length = 0;
    const anonymous = { 'x-forwarded-proto': 'https', origin };
    for (const url of ['/dashboards/private/0.0.1/web/board.js', '/dashboards/private-api/fixture/x', '/next/forge',
      '/next/embed/forge', '/api/models', '/model-media/a/b', '/api/melody/featured', '/api/config']) {
      assert.equal((await request(port, url, { headers: proxy(general) })).status, 401, 'forged ' + url);
      assert.equal((await request(port, url, { headers: anonymous })).status, 401, 'anonymous ' + url);
    }
    for (const headers of [proxy(general), anonymous]) {
      const denied = await request(port, '/dashboards/private-api/fixture/x', { headers });
      assert.equal(denied.headers['cache-control'], 'private, no-store', 'the identity denial keeps the namespace policy');
    }
    assert.deepEqual(calls(), []);
  });
});

function fakeReply() {
  const listeners = {};
  return { headersSent: false, status: 0, headers: {}, body: '', destroyed: false,
    setHeader(k, v) { this.headers[k.toLowerCase()] = v; },
    writeHead(status, headers = {}) { this.status = status; Object.assign(this.headers, headers); this.headersSent = true; return this; },
    write(chunk) { this.body += chunk; return true; },
    end(body = '') { this.body += body; this.writableEnded = true; listeners.finish?.(); return this; },
    on(name, fn) { listeners[name] = fn; }, destroy() { this.destroyed = true; listeners.close?.(); } };
}
const unitRoute = (entries, extra = {}) => {
  const lines = [];
  const { createPrivateModules } = require('../server/private_modules');
  return { lines, route: createPrivateModules({ entries, enabled: true, isOperator: () => true, originAllowed: () => true, log: line => lines.push(line), ...extra }) };
};
const unitGet = (route, url) => { const res = fakeReply(); return route.handle({ method: 'GET', url, headers: {} }, res, url, {}).then(() => res); };

test('invalid, duplicate and unsafe entries disable only their own id', async t => {
  const root = temp(t), modules = writeModules(root);
  const writable = path.join(root, 'writable-module.cjs');
  fs.copyFileSync(modules.fixture, writable); fs.chmodSync(writable, 0o666);
  const { lines, route } = unitRoute([
    { id: 'Bad_Id', path: modules.fixture }, { id: 'twice', path: modules.fixture }, { id: 'twice', path: modules.fixture },
    { id: 'relative', path: 'fixture-module.cjs' }, { id: 'bad-methods', path: modules.fixture, methods: 'GET' },
    { id: 'writable', path: writable, options: { tag: 'w' } }, { id: 'fine', path: modules.fixture, options: { tag: 'ok' } }]);
  for (const id of ['twice', 'relative', 'bad-methods']) assert.equal((await unitGet(route, `/dashboards/private-api/${id}/x`)).status, 404, id);
  assert.equal((await unitGet(route, '/dashboards/private-api/writable/x')).status, 503, 'a writable module never loads');
  assert.equal((await unitGet(route, '/dashboards/private-api/fine/x')).status, 200);
  assert.ok(lines.some(line => line.includes('duplicate id')) && lines.some(line => line.includes('invalid id')));
  assert.ok(lines.every(line => !line.includes(root)), 'logs name ids, not paths');
});

test('a module that fails after headers is cut off, and a silent one times out', async t => {
  const root = temp(t);
  const late = path.join(root, 'late-module.cjs');
  fs.writeFileSync(late, 'module.exports.create = () => async (req, res) => { res.writeHead(200); res.write("a"); throw new Error("late"); };\n');
  const silent = path.join(root, 'silent-module.cjs');
  fs.writeFileSync(silent, 'module.exports.create = () => (req, res) => { res.writeHead(200); };\n');
  const { route } = unitRoute([{ id: 'late', path: late }, { id: 'silent', path: silent }], { idleMs: 50 });
  const cut = await unitGet(route, '/dashboards/private-api/late/x');
  assert.equal(cut.status, 200);
  assert.equal(cut.destroyed, true);
  const quiet = await unitGet(route, '/dashboards/private-api/silent/x');
  assert.equal(quiet.destroyed, false);
  await new Promise(resolve => setTimeout(resolve, 120));
  assert.equal(quiet.destroyed, true, 'no bytes for the idle bound destroys the response');
});

test('a module cannot loosen the cache policy, and empty writes do not hold a response open', async t => {
  const root = temp(t);
  const loose = path.join(root, 'loose-module.cjs');
  fs.writeFileSync(loose, `module.exports.create = () => (req, res, subpath) => {
    if (subpath === 'set') res.setHeader('Cache-Control', 'public, max-age=60');
    if (subpath === 'remove') { res.removeHeader('Cache-Control'); return res.end('r'); }
    if (subpath === 'implicit') { res.setHeader('Cache-Control', 'public'); return res.end('i'); }
    if (subpath === 'array') return res.writeHead(200, ['Cache-Control', 'public', 'content-type', 'text/plain']).end('a');
    res.writeHead(200, { 'Cache-Control': 'public, max-age=60' }).end('ok');
  };\n`);
  const trickle = path.join(root, 'trickle-module.cjs');
  fs.writeFileSync(trickle, 'module.exports.create = () => (req, res) => { res.writeHead(200); const tick = setInterval(() => { if (res.destroyed) clearInterval(tick); else res.write(""); }, 10); };\n');
  const profile = writeProfile(root, { dashboards: { serverModules: [{ id: 'loose', path: loose, options: {} }] } });
  await withProfileHost(profile, tailnetArgs(operator, true), async ({ port }) => {
    for (const sub of ['object', 'set', 'array', 'remove', 'implicit']) {
      const res = await operatorGet(port, '/dashboards/private-api/loose/' + sub);
      assert.equal(res.status, 200, sub);
      assert.equal(res.headers['cache-control'], 'private, no-store', sub);
    }
  });
  const { route } = unitRoute([{ id: 'trickle', path: trickle }], { idleMs: 60 });
  const res = await unitGet(route, '/dashboards/private-api/trickle/x');
  await new Promise(resolve => setTimeout(resolve, 150));
  assert.equal(res.destroyed, true, 'zero-byte writes are not progress');
});

// Real ServerResponse: Node discards HEAD body writes, so they are not progress.
test('the idle bound counts only body bytes on the wire: HEAD, empty GET and steady GET', async t => {
  const http = require('node:http');
  const { createPrivateModules } = require('../server/private_modules');
  const root = temp(t);
  const ticker = path.join(root, 'ticker-module.cjs');
  fs.writeFileSync(ticker, `module.exports.create = () => (req, res, subpath) => {
    res.writeHead(200, { 'content-type': 'text/plain' });
    const chunk = subpath === 'empty' ? '' : 'x', started = Date.now();
    const tick = setInterval(() => {
      if (res.destroyed) return clearInterval(tick);
      if (Date.now() - started > 400) { clearInterval(tick); return res.end(); }
      res.write(chunk);
    }, 20);
  };\n`);
  const route = createPrivateModules({ entries: [{ id: 'ticker', path: ticker, methods: ['GET', 'HEAD'] }], enabled: true,
    isOperator: () => true, originAllowed: () => true, idleMs: 100 });
  const server = http.createServer((req, res) => route.handle(req, res, req.url, {}));
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const { port } = server.address();
  const fetchRaw = (method, url) => new Promise(resolve => {
    const req = http.request({ hostname: '127.0.0.1', port, path: url, method }, res => {
      let bytes = 0;
      res.on('data', chunk => { bytes += chunk.length; });
      res.on('end', () => resolve({ outcome: 'done', bytes }));
      res.on('aborted', () => resolve({ outcome: 'cut', bytes }));
      res.on('error', () => resolve({ outcome: 'cut', bytes }));
    });
    req.on('error', () => resolve({ outcome: 'cut', bytes: 0 }));
    req.end();
  });
  assert.equal((await fetchRaw('HEAD', '/dashboards/private-api/ticker/full')).outcome, 'cut', 'HEAD writes send nothing');
  assert.equal((await fetchRaw('GET', '/dashboards/private-api/ticker/empty')).outcome, 'cut', 'empty writes send nothing');
  const steady = await fetchRaw('GET', '/dashboards/private-api/ticker/full');
  assert.deepEqual([steady.outcome, steady.bytes > 0], ['done', true], 'steady body bytes keep the response alive');
});

test('an identity host serves private catalog files to the operator only', async t => {
  const root = temp(t), version = '0.0.1';
  const board = 'window.DASHBOARDS = window.DASHBOARDS || [];\n';
  fs.mkdirSync(path.join(root, 'catalog', version, 'web'), { recursive: true });
  fs.writeFileSync(path.join(root, 'catalog', version, 'web', 'board.js'), board);
  fs.writeFileSync(path.join(root, 'catalog', version, 'catalog.json'), JSON.stringify({ schema_version: 1, catalog_version: version,
    boards: [{ id: 'board', name: 'Board', kind: 'web-adapter', web: { script: 'web/board.js',
      sha256: require('node:crypto').createHash('sha256').update(board).digest('hex') } }] }));
  const profile = writeProfile(root, { dashboards: { catalogRoot: path.join(root, 'catalog') } });
  const file = `/dashboards/private/${version}/web/board.js`;
  await withProfileHost(profile, tailnetArgs(operator, true), async ({ port }) => {
    assert.equal((await operatorGet(port, file)).status, 200, 'control: the operator reads the file');
  });
  await withProfileHost(profile, tailnetArgs(operator, false), async ({ port }) => {
    assert.equal((await operatorGet(port, file)).status, 404, 'no operator binding, no private files');
    assert.equal((await operatorGet(port, `/x/..${file}`)).status, 404, 'a normalized alias is refused too');
  });
});
