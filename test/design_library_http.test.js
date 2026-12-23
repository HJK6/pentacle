'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const crypto = require('node:crypto');
const { main } = require('../server');
const L = require('../lib/design_library.cjs');
const { revision } = require('./fixtures/design_library.cjs');

async function start(t, mode = 'token', options = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'gallery-http-')), library = path.join(root, 'library');
  const r = await revision(root, options); L.publishRevision({ dir: r.dir, library });
  const profile = path.join(root, 'profile.cjs'), token = crypto.randomBytes(24).toString('hex');
  fs.writeFileSync(profile, `module.exports={appName:'DesignTest',agents:{},chatStream:{hosts:['local']},dashboards:{designLibraryRoot:${JSON.stringify(library)},designLibraryPollMs:50}}`);
  fs.writeFileSync(path.join(root, 'token'), token);
  const auth = mode === 'token' ? ['--token-file', path.join(root, 'token')] : ['--auth', 'tailscale', '--allow-login', 'operator@example.test', '--origin', 'https://app.example.ts.net'];
  const host = await main(['--profile', profile, '--port', '0', ...auth]);
  t.after(async () => { await host.close(); fs.rmSync(root, { recursive: true, force: true }); });
  const headers = mode === 'token' ? { cookie: `pentacle_web=${L.sha256(token)}` } : { 'Tailscale-User-Login': 'operator@example.test', 'X-Forwarded-Proto': 'https', 'X-Forwarded-For': '100.64.1.2', 'X-Forwarded-Host': 'app.example.ts.net' };
  const h = { root, library, r, headers, url: `http://127.0.0.1:${host.port}` };
  // Revisions are verified in the background; a test starts once the selection is.
  await until(async () => (await fetch(h.url + '/api/designs', { headers }).then(res => res.json())).projects.every(p => p.sync === 'verified'));
  return h;
}
async function until(check, ms = 5000) {
  const end = Date.now() + ms;
  for (;;) {
    if (await check()) return;
    if (Date.now() > end) throw new Error('condition not met within ' + ms + ' ms');
    await new Promise(resolve => setTimeout(resolve, 20));
  }
}
for (const mode of ['token', 'tailscale']) test(`${mode} authenticates catalog, item, prepared document and media without leaking host paths`, async t => {
  const h = await start(t, mode), id = h.r.manifest.revision_id;
  for (const route of ['/api/designs', `/api/designs/example/${id}/home`, `/design-media/example/${id}/screenshots/home.png`]) {
    const denied = await fetch(h.url + route, { redirect: 'manual' }); assert.ok([401, 302].includes(denied.status));
    assert.equal((await fetch(h.url + route, { headers: h.headers })).status, 200);
  }
  const data = await fetch(h.url + '/api/designs', { headers: h.headers }).then(r => r.json());
  assert.equal(data.projects.length, 1); assert.equal(data.authority, 'Claude Design'); assert.equal(JSON.stringify(data).includes(h.root), false);
  const config = await fetch(h.url + '/api/config', { headers: h.headers }).then(r => r.json()); assert.equal(config.dashboards.designLibraryRoot, undefined);
  const item = await fetch(h.url + `/api/designs/example/${id}/home`, { headers: h.headers }).then(r => r.json()); assert.match(item.document, /connect-src 'none'/);
  const history = await fetch(h.url + `/api/designs/example/${id}`, { headers: h.headers }).then(r => r.json()); assert.equal(history.revision_id, id);
  assert.deepEqual(history.designs, data.projects[0].designs.map(({ changed_at, ...board }) => board), 'the retained revision exposes the same resolved board geometry');
});
test('media supports byte ranges and HEAD; raw sources, traversal, stale revisions and mutations refuse', async t => {
  const h = await start(t), id = h.r.manifest.revision_id, route = `/design-media/example/${id}/screenshots/home.png`;
  const head = await fetch(h.url + route, { method: 'HEAD', headers: h.headers }); assert.equal(head.status, 200); assert.equal((await head.arrayBuffer()).byteLength, 0);
  const part = await fetch(h.url + route, { headers: { ...h.headers, range: 'bytes=0-3' } }); assert.equal(part.status, 206); assert.match(part.headers.get('content-range'), /^bytes 0-3\//); assert.equal((await part.arrayBuffer()).byteLength, 4);
  for (const range of ['bytes=999999-', 'bytes=2-1', 'bytes=-0', 'bytes=0-1,3-4']) assert.equal((await fetch(h.url + route, { headers: { ...h.headers, range } })).status, 416);
  for (const bad of [`/design-media/example/${id}/source/index.html`, `/design-media/example/${id}/screenshots/%2e%2e%2fsource/index.html`, `/api/designs/example/${'a'.repeat(64)}/home`, `/api/designs/example/${id}/missing`]) assert.equal((await fetch(h.url + bad, { headers: h.headers })).status, 404);
  const png = path.join(h.library, 'projects/example/revisions', id, 'screenshots/home.png'); fs.writeFileSync(png, 'changed'); assert.equal((await fetch(h.url + route, { headers: h.headers })).status, 404);
});

test('a retained board returns its original geometry after a different board is selected', async t => {
  const configure = (id, x) => descriptor => {
    descriptor.designs = [{ id, title: id, nodes: [{ type: 'screen', view: 'home', x, y: 20 }] }];
  };
  const h = await start(t, 'token', { configure: configure('saved-board', 10) });
  const original = h.r.manifest.revision_id;
  const next = await revision(path.join(h.root, 'next'), { configure: configure('current-board', 90) });
  L.publishRevision({ dir: next.dir, library: h.library });
  const get = route => fetch(h.url + route, { headers: h.headers }).then(r => r.json());
  await until(async () => (await get('/api/designs')).projects[0].revision_id === next.manifest.revision_id);
  const retained = await get(`/api/designs/example/${original}`);
  assert.equal(retained.revision_id, original);
  assert.deepEqual(retained.designs.map(design => [design.id, design.nodes[0].view, design.nodes[0].x]), [['saved-board', 'home', 10]]);
  assert.deepEqual((await get('/api/designs')).projects[0].designs.map(design => design.id), ['current-board']);
});
test('large media HEAD and tiny ranges avoid whole-file buffering and repeated full verification', async t => {
  const h = await start(t, 'token', { mediaBytes: 8 * 1024 * 1024 }), id = h.r.manifest.revision_id;
  const original = fs.readFileSync, reads = [];
  fs.readFileSync = function(file, ...args) { if (String(file).endsWith('videos/large.mp4')) reads.push(String(file)); return original.call(this, file, ...args); };
  t.after(() => { fs.readFileSync = original; });
  // Catalog discovery verifies a new immutable revision once; no readFileSync
  // may allocate the complete media, including on that cold verification.
  await fetch(h.url + '/api/designs', { headers: h.headers });
  const originalOpen = fs.openSync, originalRead = fs.readSync, originalClose = fs.closeSync, mediaFds = new Set(); let verificationBytes = 0;
  fs.openSync = function(file, ...args) { const fd = originalOpen.call(this, file, ...args); if (String(file).endsWith('videos/large.mp4')) mediaFds.add(fd); return fd; };
  fs.readSync = function(fd, ...args) { const size = originalRead.call(this, fd, ...args); if (mediaFds.has(fd)) verificationBytes += size; return size; };
  fs.closeSync = function(fd) { mediaFds.delete(fd); return originalClose.call(this, fd); };
  t.after(() => { fs.openSync = originalOpen; fs.readSync = originalRead; fs.closeSync = originalClose; });
  const route = h.url + `/design-media/example/${id}/videos/large.mp4`;
  const head = await fetch(route, { method: 'HEAD', headers: h.headers }); assert.equal(head.status, 200); assert.equal(Number(head.headers.get('content-length')), 8 * 1024 * 1024);
  const range = await fetch(route, { headers: { ...h.headers, range: 'bytes=0-3' } }); assert.equal(range.status, 206); assert.deepEqual(Buffer.from(await range.arrayBuffer()), Buffer.alloc(4, 42));
  assert.deepEqual(reads, [], 'large media must use bounded hashing and ranged file streams, including cold discovery');
  assert.equal(verificationBytes, 0, 'unchanged, previously verified media must not be fully rehashed for HEAD or seeking');
});

test('catalog resolves boards, tracks selected lineage and revalidates with an authenticated ETag', async t => {
  function configure(color, sourceRevision) {
    return (descriptor, payload) => {
      const view = descriptor.views[0];
      fs.writeFileSync(path.join(payload, 'index.html'), '<link rel="stylesheet" href="color.css"><h1>A</h1>');
      fs.writeFileSync(path.join(payload, 'color.css'), `body{color:${color}}`);
      fs.writeFileSync(path.join(payload, 'b.html'), '<h1>B</h1>');
      descriptor.source_revision = sourceRevision;
      descriptor.files = L.inventory(payload);
      descriptor.views.push({ ...view, id: 'second', title: 'Second', entry: 'b.html' });
      descriptor.designs = [
        { id: 'design-a', title: 'A', nodes: [{ type: 'screen', view: 'home' }] },
        { id: 'design-b', title: 'B', nodes: [{ type: 'screen', view: 'second', x: 10, y: 20 }] },
      ];
    };
  }
  const dates = ['2026-01-01T10:00:00Z', '2026-01-02T10:00:00Z', '2026-01-03T10:00:00Z'];
  const h = await start(t, 'token', { configure: configure('red', 'a'), importedAt: dates[0], legacyPreparation: true });
  const url = h.url + '/api/designs';
  const get = tag => fetch(url, { headers: tag ? { ...h.headers, 'If-None-Match': tag } : h.headers });
  const selected = id => until(async () => { const p = (await get().then(res => res.json())).projects[0]; return p.revision_id === id && p.sync === 'verified'; });
  const initial = await get();
  const originalTag = initial.headers.get('etag');
  assert.match(originalTag, /^"[a-f0-9]{64}"$/);
  const original = (await initial.json()).projects[0];
  assert.deepEqual(original.designs.map(({ id, changed_at }) => [id, changed_at]), [['design-a', dates[0]], ['design-b', dates[0]]]);
  assert.deepEqual(original.designs[1].nodes[0], {
    type: 'screen', view: 'second', x: 10, y: 20, title: 'Second', w: 800, h: 600,
  });
  const unchanged = await get('W/' + originalTag);
  assert.equal(unchanged.status, 304);
  assert.equal(await unchanged.text(), '');
  assert.equal((await fetch(url, { headers: { 'If-None-Match': originalTag }, redirect: 'manual' })).status, 401);

  const b = await revision(path.join(h.root, 'b'), { configure: configure('green', 'b'), importedAt: dates[1] });
  L.publishRevision({ dir: b.dir, library: h.library });
  await selected(b.manifest.revision_id);
  const afterPublish = await get(originalTag);
  assert.equal(afterPublish.status, 200);
  const nextTag = afterPublish.headers.get('etag');
  assert.notEqual(nextTag, originalTag);
  assert.deepEqual((await afterPublish.json()).projects[0].designs.map(design => design.changed_at), [dates[1], dates[0]]);

  const c = await revision(path.join(h.root, 'c'), { configure: configure('green', 'c'), importedAt: dates[2] });
  L.publishRevision({ dir: c.dir, library: h.library });
  await selected(c.manifest.revision_id);
  const afterThird = await get(nextTag);
  assert.equal(afterThird.status, 200);
  assert.deepEqual((await afterThird.json()).projects[0].designs.map(design => design.changed_at), [dates[1], dates[0]]);
  L.rollback({ library: h.library, project: 'example', revision: h.r.manifest.revision_id });
  await selected(h.r.manifest.revision_id);
  const afterRollback = await get(afterThird.headers.get('etag'));
  assert.equal(afterRollback.status, 200);
  const restored = (await afterRollback.json()).projects[0];
  assert.equal(restored.revision_id, original.revision_id);
  assert.deepEqual(restored.designs.map(design => design.changed_at), [dates[0], dates[0]]);
});

test('Design link media resolves a board or screen inside its pinned revision', async t => {
  const h = await start(t, 'token', { configure(descriptor) {
    descriptor.designs = [{ id: 'orders', title: 'Orders', nodes: [{ type: 'screen', view: 'home' }] }];
  } });
  const url = h.url + '/design-media/example/' + h.r.manifest.revision_id + '/design-preview/';
  const denied = await fetch(url + 'orders', { redirect: 'manual' });
  assert.ok([302, 401].includes(denied.status));
  const direct = await fetch(url.replace('/design-preview/', '/screenshots/') + 'home.png', { headers: h.headers });
  const expected = Buffer.from(await direct.arrayBuffer());
  assert.ok(expected.length > 8);
  for (const target of ['orders', 'orders/home']) {
    const response = await fetch(url + target, { headers: h.headers });
    assert.equal(response.status, 200);
    assert.equal(response.headers.get('content-type'), 'image/png');
    assert.deepEqual(Buffer.from(await response.arrayBuffer()), expected);
  }
  for (const target of ['missing', 'orders/no-view', 'orders/', 'orders/%68ome', 'orders/home/extra']) {
    assert.equal((await fetch(url + target, { headers: h.headers })).status, 404);
  }
});

test('retained manifest names only its own boards and screen membership after a newer publication', async t => {
  const fixture = await start(t, 'token', { configure(descriptor) {
    descriptor.designs = [{ id: 'original-board', title: 'Original', nodes: [{ type: 'screen', view: 'home' }] }];
  } });
  const old = fixture.r.manifest.revision_id;
  const next = await revision(path.join(fixture.root, 'next'), { configure(descriptor) {
    descriptor.designs = [{ id: 'new-board', title: 'New', nodes: [{ type: 'screen', view: 'home' }] }];
  } });
  L.publishRevision({ dir: next.dir, library: fixture.library });
  const get = route => fetch(fixture.url + route, { headers: fixture.headers });
  await until(async () => (await get('/api/designs').then(r => r.json())).projects[0]?.revision_id === next.manifest.revision_id);
  const manifest = await get(`/api/designs/example/${old}`).then(r => r.json());
  assert.equal(manifest.complete, true);
  assert.deepEqual(manifest.designs.map(({ id, title, nodes }) => ({
    id, title, nodes: nodes.filter(node => node.type === 'screen').map(({ type, view }) => ({ type, view })),
  })), [{ id: 'original-board', title: 'Original', nodes: [{ type: 'screen', view: 'home' }] }]);
  assert.equal((await get(`/design-media/example/${old}/design-preview/original-board/home`)).headers.get('content-type'), 'image/png');
  assert.equal((await get(`/design-media/example/${old}/design-preview/new-board/home`)).status, 404);
});

// The design routes alone, on a plain server, with the poll and sweep intervals
// and the verification worker chosen by the test.
const http = require('node:http');
const zlib = require('node:zlib');
const { createDesignRoutes } = require('../server/designs');
async function serveRoutes(t, library, options = {}) {
  const routes = createDesignRoutes({ libraryRoot: library, pollMs: 50, sweepMs: 60000, ...options });
  const server = http.createServer((req, res) => { if (!routes.handle(req, res, new URL(req.url, 'http://x').pathname)) res.writeHead(418).end(); });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(async () => { await routes.close(); await new Promise(resolve => server.close(resolve)); });
  const url = 'http://127.0.0.1:' + server.address().port;
  const listing = (headers = {}) => fetch(url + '/api/designs', { headers }).then(res => res.json());
  const project = async id => (await listing()).projects.find(p => p.id === id);
  return { routes, url, listing, project, get: (route, headers = {}) => fetch(url + route, { headers }) };
}
async function libraryWith(t, options = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'gallery-live-')), library = path.join(root, 'library');
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const r = await revision(path.join(root, 'a'), { thumbnails: true, ...options });
  L.publishRevision({ dir: r.dir, library });
  return { root, library, r };
}
const verifiedAt = (s, project, id) => until(async () => { const p = await s.project(project); return p?.sync === 'verified' && p.revision_id === id; });
const file = (lib, id, rel) => path.join(lib.library, 'projects/example/revisions', id, rel);

test('the listing names thumbnails, screenshot hashes and document hashes in one shape', async t => {
  const lib = await libraryWith(t), s = await serveRoutes(t, lib.library), id = lib.r.manifest.revision_id;
  await verifiedAt(s, 'example', id);
  const view = (await s.project('example')).manifest.views[0], digests = new Map(lib.r.manifest.files.map(f => [f.path, f.sha256]));
  assert.deepEqual(view.thumbnail, { path: 'thumbnails/home.webp', width: 640, height: 480, sha256: digests.get('thumbnails/home.webp') });
  assert.deepEqual(view.screenshots, [{ name: 'Home', path: 'screenshots/home.png', sha256: digests.get('screenshots/home.png') }]);
  assert.equal(view.document_sha256, digests.get(lib.r.manifest.views[0].prepared));
  const legacy = await libraryWith(t, { thumbnails: false }), old = await serveRoutes(t, legacy.library);
  await verifiedAt(old, 'example', legacy.r.manifest.revision_id);
  assert.equal((await old.project('example')).manifest.views[0].thumbnail, null);
});

test('hash addresses serve pictures and documents of verified revisions with immutable caching; server-built JSON stays no-store', async t => {
  const lib = await libraryWith(t, { configure(d) { d.designs = [{ id: 'orders', title: 'Orders', nodes: [{ type: 'screen', view: 'home' }] }]; } });
  const other = await revision(path.join(lib.root, 'other'), { id: 'other', thumbnails: 'other-', html: require('./fixtures/design_library.cjs').HTML.replace('Fixture design', 'Other design') });
  L.publishRevision({ dir: other.dir, library: lib.library });
  const s = await serveRoutes(t, lib.library), id = lib.r.manifest.revision_id;
  await verifiedAt(s, 'example', id); await verifiedAt(s, 'other', other.manifest.revision_id);
  const digests = new Map(lib.r.manifest.files.map(f => [f.path, f.sha256])), png = digests.get('screenshots/home.png'), webp = digests.get('thumbnails/home.webp');
  const doc = digests.get(lib.r.manifest.views[0].prepared), otherWebp = other.manifest.files.find(f => f.path === 'thumbnails/home.webp').sha256;
  for (const route of [`/design-media/example/${id}/screenshots/home.png`, `/design-media/example/${id}/design-preview/orders`, `/design-media/example/sha256/${png}.png`, `/design-media/example/sha256/${webp}.webp`, `/api/designs/example/sha256/${doc}`]) {
    const res = await s.get(route);
    assert.equal(res.status, 200, route); assert.equal(res.headers.get('cache-control'), 'private, max-age=31536000, immutable', route);
  }
  for (const route of ['/api/designs', `/api/designs/example/${id}`, `/api/designs/example/${id}/home`]) assert.equal((await s.get(route)).headers.get('cache-control'), route === '/api/designs' ? 'private, no-store' : 'no-store', route);
  const picture = await s.get(`/design-media/example/sha256/${webp}.webp`);
  assert.equal(picture.headers.get('content-type'), 'image/webp');
  assert.deepEqual(Buffer.from(await picture.arrayBuffer()), fs.readFileSync(file(lib, id, 'thumbnails/home.webp')));
  const part = await s.get(`/design-media/example/sha256/${png}.png`, { range: 'bytes=0-3' });
  assert.equal(part.status, 206); assert.equal(part.headers.get('content-type'), 'image/png'); assert.equal((await part.arrayBuffer()).byteLength, 4);
  assert.equal((await s.get(`/design-media/example/sha256/${png}.png`, { range: 'bytes=2-1' })).status, 416);
  const document = await s.get(`/api/designs/example/sha256/${doc}`).then(res => res.json());
  assert.deepEqual(Object.keys(document), ['document']); assert.match(document.document, /connect-src 'none'/);
  assert.equal(document.document, fs.readFileSync(file(lib, id, lib.r.manifest.views[0].prepared), 'utf8'));
  for (const route of [
    `/design-media/example/sha256/${'0'.repeat(64)}.png`, `/design-media/example/sha256/${otherWebp}.webp`, `/design-media/example/sha256/${png.slice(1)}.png`,
    `/design-media/example/sha256/${png.toUpperCase()}.png`, `/design-media/example/sha256/${png}.webp`, `/design-media/example/sha256/${png}`, `/design-media/example/sha256/${png}.png/x`,
    `/design-media/example/${id}/thumbnails/home.webp`, `/api/designs/example/sha256/${png}`, `/api/designs/example/sha256/${'0'.repeat(64)}`, `/api/designs/other/sha256/${doc}`,
  ]) assert.equal((await s.get(route)).status, 404, route);

  // A revision that is not yet verified is unknown, by revision and by hash.
  const next = await revision(path.join(lib.root, 'next'), { thumbnails: 'next-', configure(d) { d.source_revision = 'next'; } });
  const slow = await libraryWith(t);
  L.publishRevision({ dir: next.dir, library: slow.library });
  process.env.PENTACLE_TEST_VERIFY_HOLD_MS = '1500'; t.after(() => { delete process.env.PENTACLE_TEST_VERIFY_HOLD_MS; });
  const held = await serveRoutes(t, slow.library, { workerFile: path.join(__dirname, 'fixtures/design_slow_worker.cjs') });
  const nextWebp = next.manifest.files.find(f => f.path === 'thumbnails/home.webp').sha256;
  assert.equal((await held.get(`/design-media/example/sha256/${nextWebp}.webp`)).status, 404);
  assert.equal((await held.get(`/api/designs/example/${next.manifest.revision_id}`)).status, 404);
});

test('an unchanged listing is answered 304 without reading the library', async t => {
  // A queued file watcher scan would also reach the filesystem spy below.
  const lib = await libraryWith(t), s = await serveRoutes(t, lib.library, { pollMs: 3600000, watchFiles: false });
  await verifiedAt(s, 'example', lib.r.manifest.revision_id);
  await s.routes.live.idle();
  const tag = (await s.get('/api/designs')).headers.get('etag'), touched = [];
  const watch = (target, names) => {
    for (const name of names) {
      const original = target[name];
      target[name] = function(file, ...rest) { if (String(file).startsWith(lib.root)) touched.push(name + ' ' + file); return original.call(this, file, ...rest); };
      t.after(() => { target[name] = original; });
    }
  };
  watch(fs, ['readFileSync', 'readdirSync', 'statSync', 'lstatSync', 'openSync', 'realpathSync', 'existsSync']);
  watch(fs.promises, ['readFile', 'readdir', 'stat', 'lstat', 'open']);
  for (const coding of ['identity', 'gzip', 'br']) {
    const res = await s.get('/api/designs', { 'If-None-Match': tag, 'Accept-Encoding': coding });
    assert.equal(res.status, 304); assert.equal(res.headers.get('etag'), tag);
  }
  assert.deepEqual(touched, []);
});

test('each change shows in the listing within 5 s and conflicts within the sweep', async t => {
  const lib = await libraryWith(t), s = await serveRoutes(t, lib.library, { pollMs: 5000, sweepMs: 1000 }), a = lib.r.manifest.revision_id;
  await verifiedAt(s, 'example', a);
  const within = (check, ms = 5000) => until(check, ms);
  // A new project folder.
  const other = await revision(path.join(lib.root, 'other'), { id: 'other', thumbnails: 'o-' });
  L.publishRevision({ dir: other.dir, library: lib.library });
  await within(async () => (await s.project('other'))?.sync === 'verified');
  // A new retained revision and a change of current.json, then a verification finishing.
  const b = await revision(path.join(lib.root, 'b'), { thumbnails: 'b-', configure(d) { d.source_revision = 'b'; } });
  L.publishRevision({ dir: b.dir, library: lib.library });
  await within(async () => { const p = await s.project('example'); return p.revision_id === b.manifest.revision_id && p.revisions.length === 2; });
  // History entries alone: without its ancestor a legacy board dates from its own revision.
  const history = path.join(lib.library, 'projects/example/history');
  const dated = async () => (await s.project('example')).designs[0].changed_at;
  assert.equal(await dated(), lib.r.manifest.imported_at);
  for (const name of fs.readdirSync(history)) fs.rmSync(path.join(history, name));
  await within(async () => await dated() === b.manifest.imported_at);
  // A conflict copy deep in a revision is found by the sweep.
  fs.writeFileSync(path.join(lib.library, 'projects/example/revisions', a, 'source', 'index.sync-conflict-20260101-000000-ABCDEFG.html'), 'x');
  await within(async () => (await s.project('example')).sync === 'conflict', 6500);
});

test('a file altered after verification is refused at once, then the revision is dropped and the listing falls back', async t => {
  const lib = await libraryWith(t), a = lib.r.manifest.revision_id;
  const b = await revision(path.join(lib.root, 'b'), { thumbnails: 'b-', configure(d) { d.source_revision = 'b'; } });
  L.publishRevision({ dir: b.dir, library: lib.library });
  const s = await serveRoutes(t, lib.library, { sweepMs: 400 });
  await verifiedAt(s, 'example', b.manifest.revision_id);
  await until(async () => (await s.get(`/api/designs/example/${a}`)).status === 200, 3000);
  const shot = file({ library: lib.library }, b.manifest.revision_id, 'screenshots/home.png');
  const digest = b.manifest.files.find(f => f.path === 'screenshots/home.png').sha256;
  fs.chmodSync(shot, 0o644); fs.writeFileSync(shot, 'altered');
  assert.equal((await s.get(`/design-media/example/${b.manifest.revision_id}/screenshots/home.png`)).status, 404, 'refused at once');
  const docPath = b.manifest.views[0].prepared, doc = file({ library: lib.library }, b.manifest.revision_id, docPath);
  fs.chmodSync(doc, 0o644); fs.appendFileSync(doc, ' ');
  assert.equal((await s.get(`/api/designs/example/${b.manifest.revision_id}/home`)).status, 404, 'a prepared document is checked too');
  await until(async () => { const p = await s.project('example'); return p.revision_id === a && p.sync === 'pending'; }, 3000);
  assert.equal((await s.get(`/design-media/example/sha256/${digest}.png`)).status, 200, 'the same picture is still served from the intact revision');
  assert.equal((await s.get(`/api/designs/example/${b.manifest.revision_id}`)).status, 404);
});

test('a cold start lists projects as pending until verified, then serves every retained revision unasked', async t => {
  const lib = await libraryWith(t), a = lib.r.manifest.revision_id;
  const b = await revision(path.join(lib.root, 'b'), { thumbnails: 'b-', configure(d) { d.source_revision = 'b'; } });
  L.publishRevision({ dir: b.dir, library: lib.library });
  process.env.PENTACLE_TEST_VERIFY_HOLD_MS = '700'; t.after(() => { delete process.env.PENTACLE_TEST_VERIFY_HOLD_MS; });
  const s = await serveRoutes(t, lib.library, { workerFile: path.join(__dirname, 'fixtures/design_slow_worker.cjs') });
  const cold = await s.project('example');
  assert.equal(cold.sync, 'pending'); assert.equal(cold.manifest, null);
  await verifiedAt(s, 'example', b.manifest.revision_id);
  await until(async () => (await s.get(`/design-media/example/${a}/screenshots/home.png`)).status === 200, 3000);
});

test('the listing and a document by hash are sent gzip or brotli with one ETag, and every design route reports its time', async t => {
  const lib = await libraryWith(t), s = await serveRoutes(t, lib.library), id = lib.r.manifest.revision_id;
  await verifiedAt(s, 'example', id);
  const raw = await s.get('/api/designs', { 'Accept-Encoding': 'identity' }), body = Buffer.from(await raw.arrayBuffer()), tag = raw.headers.get('etag');
  assert.equal(tag, '"' + L.sha256(body) + '"'); assert.equal(raw.headers.get('vary'), 'accept-encoding');
  const doc = lib.r.manifest.files.find(f => f.path === lib.r.manifest.views[0].prepared).sha256;
  for (const [coding, decode] of [['gzip', zlib.gunzipSync], ['br', zlib.brotliDecompressSync]]) {
    for (const route of ['/api/designs', `/api/designs/example/sha256/${doc}`]) {
      const res = await new Promise((resolve, reject) => http.get(s.url + route, { headers: { 'accept-encoding': coding } }, res => { const parts = []; res.on('data', c => parts.push(c)); res.on('end', () => resolve({ headers: res.headers, body: Buffer.concat(parts) })); }).on('error', reject));
      assert.equal(res.headers['content-encoding'], coding, route); assert.equal(res.headers.vary, 'accept-encoding', route);
      const plain = JSON.parse(decode(res.body));
      if (route === '/api/designs') { assert.equal(res.headers.etag, tag); assert.deepEqual(plain, JSON.parse(body)); } else assert.deepEqual(Object.keys(plain), ['document']);
    }
    const again = await s.get('/api/designs', { 'Accept-Encoding': coding, 'If-None-Match': tag });
    assert.equal(again.status, 304);
  }
  const png = lib.r.manifest.files.find(f => f.path === 'screenshots/home.png').sha256;
  for (const route of ['/api/designs', `/api/designs/example/${id}`, `/api/designs/example/${id}/home`, `/design-media/example/${id}/screenshots/home.png`, `/design-media/example/sha256/${png}.png`, `/api/designs/example/sha256/${doc}`, '/api/designs/example/missing']) {
    assert.match((await s.get(route)).headers.get('server-timing') || '', /^designs;dur=\d+(\.\d+)?$/, route);
  }
  assert.match((await s.get('/api/designs', { 'If-None-Match': tag })).headers.get('server-timing') || '', /^designs;dur=/);
});

test('a verification holding its worker for 2 s does not delay an unchanged listing', async t => {
  const lib = await libraryWith(t), a = lib.r.manifest.revision_id;
  process.env.PENTACLE_TEST_VERIFY_HOLD_MS = '2000'; t.after(() => { delete process.env.PENTACLE_TEST_VERIFY_HOLD_MS; });
  const s = await serveRoutes(t, lib.library, { pollMs: 50, workerFile: path.join(__dirname, 'fixtures/design_slow_worker.cjs') });
  await verifiedAt(s, 'example', a);
  await s.routes.live.idle();
  const tag = (await s.get('/api/designs')).headers.get('etag');
  const b = await revision(path.join(lib.root, 'b'), { thumbnails: 'b-', configure(d) { d.source_revision = 'b'; } });
  L.publishRevision({ dir: b.dir, library: lib.library });
  await new Promise(resolve => setTimeout(resolve, 300));
  const agent = new http.Agent({ keepAlive: true }); t.after(() => agent.destroy());
  const ask = headers => new Promise((resolve, reject) => { const began = performance.now(); http.get(s.url + '/api/designs', { agent, headers }, res => { res.resume(); res.on('end', () => resolve({ status: res.statusCode, etag: res.headers.etag, ms: performance.now() - began })); }).on('error', reject); });
  const pending = await ask({});
  const times = [];
  for (let i = 0; i < 10; i++) times.push((await ask({ 'if-none-match': pending.etag })).ms);
  assert.ok(Math.max(...times) < 250, 'slowest answer ' + Math.max(...times).toFixed(1) + ' ms');
  assert.notEqual(pending.etag, tag, 'the new selection is listed as pending meanwhile');
  await verifiedAt(s, 'example', b.manifest.revision_id);
});

test('a large document by hash is compressed in well under half a second', async t => {
  // About 2.9 MB of high-entropy text, as inlined assets are: brotli at its default
  // quality takes seconds on this, at quality 6 tens of milliseconds.
  const filler = crypto.randomBytes(2200000).toString('base64');
  const html = require('./fixtures/design_library.cjs').HTML.replace('Fixture design', filler);
  const lib = await libraryWith(t, { html }), s = await serveRoutes(t, lib.library);
  await verifiedAt(s, 'example', lib.r.manifest.revision_id);
  const doc = lib.r.manifest.files.find(f => f.path === lib.r.manifest.views[0].prepared);
  assert.ok(doc.size > 1024 * 1024, 'document is ' + doc.size + ' bytes');
  for (const coding of ['br', 'gzip']) {
    const began = performance.now();
    const res = await s.get(`/api/designs/example/sha256/${doc.sha256}`, { 'Accept-Encoding': coding });
    await res.arrayBuffer();
    const ms = performance.now() - began;
    assert.equal(res.status, 200); assert.ok(ms < 400, `${coding} took ${ms.toFixed(0)} ms`);
  }
});

test('the 5 s timer alone finds a change when file events are off', async t => {
  const lib = await libraryWith(t), a = lib.r.manifest.revision_id;
  const b = await revision(path.join(lib.root, 'b'), { thumbnails: 'b-', configure(d) { d.source_revision = 'b'; } });
  L.publishRevision({ dir: b.dir, library: lib.library });
  const s = await serveRoutes(t, lib.library, { pollMs: 5000, watchFiles: false });
  await verifiedAt(s, 'example', b.manifest.revision_id);
  await until(async () => (await s.project('example')).revisions.length === 2);
  const rolled = Date.now();
  L.rollback({ library: lib.library, project: 'example', revision: a });
  await verifiedAt(s, 'example', a).catch(() => {});
  const p = await s.project('example');
  assert.equal(p.revision_id, a); assert.ok(Date.now() - rolled <= 5500, 'seen after ' + (Date.now() - rolled) + ' ms');
});

test('the response encoding follows the request’s weights', () => {
  const { encoding } = require('../server/designs');
  assert.equal(encoding('gzip, deflate, br'), 'br');
  assert.equal(encoding('br;q=0.5, gzip;q=1'), 'gzip');
  assert.equal(encoding('br;q=0, gzip'), 'gzip');
  assert.equal(encoding('*'), 'br');
  assert.equal(encoding('identity'), null);
  assert.equal(encoding(''), null);
});
