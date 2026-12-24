'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const L = require('../lib/design_library.cjs');
const fixture = require('./fixtures/design_library.cjs');
const { createDesignRoutes } = require('../server/designs.js');

function scratch(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'design-reader-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return root;
}

test('a plain rollback keeps compact revision, flow and hash links readable until a component changes', async t => {
  const root = scratch(t), library = path.join(root, 'library');
  const legacy = await fixture.revision(path.join(root, 'legacy'));
  assert.equal(legacy.manifest.schema, 'design-library.v1');
  assert.equal(legacy.manifest.profile.storage, undefined);
  const plain = L.publishRevision({ dir: legacy.dir, library }).revision_id;
  const { dir, raw, component } = await fixture.compactRevision(path.join(root, 'compact'));
  const compact = L.publishRevision({ dir, library }).revision_id;
  const digest = L.sha256(raw);
  const routes = createDesignRoutes({ libraryRoot: library, watchFiles: false, pollMs: 60000 });
  const server = http.createServer((req, res) => routes.handle(req, res, req.url));
  t.after(async () => {
    await routes.close();
    await new Promise(resolve => server.close(resolve));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const fetchPath = url => fetch('http://127.0.0.1:' + server.address().port + url);
  const project = async () => (await (await fetchPath('/api/designs')).json()).projects[0];
  const selected = async () => {
    await routes.live.poll();
    await routes.live.sweep();
    await routes.live.idle();
    return project();
  };
  await routes.live.ready;
  const current = await selected();
  assert.equal(current.revision_id, compact);
  assert.equal(current.manifest.views[0].document_sha256, digest);
  const base = '/api/designs/example/';
  const urls = [base + compact + '/home', base + compact + '/media', base + 'sha256/' + digest];
  L.rollback({ library, project: 'example', revision: plain });
  assert.equal((await selected()).revision_id, plain);
  assert.equal((await fetchPath(base + plain + '/home')).status, 200);
  for (const url of urls) {
    const response = await fetchPath(url);
    assert.equal(response.status, 200);
    const value = await response.json();
    assert.deepEqual(Object.keys(value).sort(), url === urls[2] ? ['document'] : ['document', 'item']);
    assert.ok(raw.equals(Buffer.from(value.document)));
  }
  assert.equal((await fetchPath('/design-media/example/' + compact + '/' + component)).status, 404);
  const asset = path.join(library, 'projects/example/revisions', compact, component);
  const saved = fs.readFileSync(asset);
  fs.chmodSync(asset, 0o644);
  fs.writeFileSync(asset, Buffer.alloc(saved.length, 98));
  for (const url of urls) assert.equal((await fetchPath(url)).status, 404);
  fs.unlinkSync(asset);
  assert.equal((await selected()).revision_id, plain);
  assert.equal((await fetchPath(urls[2])).status, 404);
  fs.writeFileSync(asset, saved);
  await selected();
  assert.equal((await fetchPath(urls[2])).status, 200);
});

test('compact preflight counts every insertion and plain page before opening document data', () => {
  const { validate } = require('../lib/design_documents.cjs');
  const sha256 = 'a'.repeat(64), files = [{ path: 'prepared/shared/' + sha256 + '.b64', size: L.LIMITS.prepared / 2, sha256 }];
  const m = { schema: 'design-library.v2', profile: { storage: 'shared-data.v1' }, views: [], flows: [], documents: {}, files };
  for (let i = 0; i < 16; i++) {
    const prepared = 'prepared/' + i + '.html';
    m.views.push({ prepared });
    files.push({ path: prepared, size: 0 });
    m.documents[prepared] = { sha256, parts: [[0, sha256], [0, sha256]] };
  }
  validate(m, L.LIMITS); // 16 * 32 MiB, with just one 16 MiB component
  m.views.push({ prepared: 'prepared/plain.html' });
  files.push({ path: 'prepared/plain.html', size: 1 });
  assert.throws(() => validate(m, L.LIMITS), /size limit/);
  files.pop();
  m.views.pop();
  files[1].size++;
  assert.throws(() => validate(m, L.LIMITS), /size limit/);
});

test('compact verification refuses invalid references and incorrect expanded hashes even with a new identity', async t => {
  const { dir, manifest } = await fixture.compactRevision(scratch(t), { flow: false });
  const rel = manifest.views[0].prepared;
  function check(change, reason) {
    const m = structuredClone(manifest);
    change(m.documents[rel], m);
    m.revision_id = L.revisionIdentity(m);
    L.atomicJson(path.join(dir, 'manifest.json'), m);
    assert.throws(() => L.verifyRevision(dir), reason);
  }
  check(doc => { doc.parts[0][0] = -1; }, /insertion/);
  check(doc => { doc.parts.reverse(); }, /insertion/);
  check(doc => { doc.parts[1][0] = Number.MAX_SAFE_INTEGER; }, /insertion/);
  check(doc => { doc.parts[0][1] = '../escape'; }, /insertion/);
  check(doc => { doc.parts[0][1] = 'f'.repeat(64); }, /component/);
  check(doc => { doc.sha256 = 'f'.repeat(64); }, /document hash/);
  check((doc, m) => { m.schema = 'design-library.v1'; }, /prepared documents/);
  L.atomicJson(path.join(dir, 'manifest.json'), manifest);
  const component = path.join(dir, manifest.files.find(f => f.path.endsWith('.b64')).path);
  fs.unlinkSync(component);
  assert.throws(() => L.verifyRevision(dir), /ENOENT/);
  fs.symlinkSync(path.join(dir, rel), component);
  assert.throws(() => L.verifyRevision(dir), /symlink/);
});

test('compact input identity requires the shared storage profile', async t => {
  const { dir, manifest } = await fixture.compactRevision(scratch(t), { flow: false });
  const original = L.verifyRevision(dir).input_id;
  for (const storage of [undefined, 'unknown']) {
    manifest.profile.storage = storage;
    manifest.input_id = L.inputIdentity(manifest.provenance, manifest.profile);
    assert.notEqual(manifest.input_id, original);
    manifest.revision_id = L.revisionIdentity(manifest);
    L.atomicJson(path.join(dir, 'manifest.json'), manifest);
    assert.throws(() => L.verifyRevision(dir), /storage/);
  }
});

test('the browser parity check of a compact revision measures the complete page', async t => {
  const { checkRevision } = require('../lib/design_parity.cjs');
  const { dir, raw } = await fixture.compactRevision(scratch(t), { flow: false });
  const seen = [];
  assert.deepEqual(await checkRevision(dir, null, async screens => { seen.push(...screens); }), { checked: 1, reused: 0 });
  assert.equal(seen[0].html, raw.toString('utf8'));
});

test('a compact page named by several views is refused before any page or part is read', async t => {
  const { dir, manifest } = await fixture.compactRevision(scratch(t), { flow: false });
  const m = structuredClone(manifest);
  m.views.push({ ...structuredClone(m.views[0]), id: 'alias' });
  m.revision_id = L.revisionIdentity(m);
  for (const view of m.views) if (view.generated) view.generated.revision_id = m.revision_id;
  L.atomicJson(path.join(dir, 'manifest.json'), m);
  fs.unlinkSync(path.join(dir, m.files.find(f => f.path.endsWith('.b64')).path));
  assert.throws(() => L.verifyRevision(dir), /prepared page shared by several views/);
});

test('the parity check uses the verified record and reads parts only at their verified sizes', async t => {
  const { checkRevision } = require('../lib/design_parity.cjs');
  const { dir, raw, component } = await fixture.compactRevision(scratch(t), { flow: false });
  const record = { dir, manifest: L.verifyRevision(dir) }, seen = [];
  const collect = async screens => { seen.push(...screens.map(s => s.html)); };
  // Synced after verification: a manifest without the documents must not be used.
  const stripped = structuredClone(record.manifest); delete stripped.documents; stripped.schema = 'design-library.v1';
  L.atomicJson(path.join(dir, 'manifest.json'), stripped);
  await checkRevision(record, null, collect);
  assert.deepEqual(seen, [raw.toString('utf8')]);
  L.atomicJson(path.join(dir, 'manifest.json'), record.manifest);
  const part = path.join(dir, component), saved = fs.readFileSync(part);
  fs.chmodSync(part, 0o644);
  fs.writeFileSync(part, Buffer.concat([saved, saved]));
  await assert.rejects(checkRevision(record, null, collect), /changed after verification/);
  fs.writeFileSync(part, saved);
  assert.equal(seen.length, 1);
});

test('the parity check of a finished compact folder verifies the expansion budget before reading parts', async t => {
  const { checkRevision } = require('../lib/design_parity.cjs');
  const { dir, manifest } = await fixture.compactRevision(scratch(t), { flow: false });
  const m = structuredClone(manifest), doc = m.documents[m.views[0].prepared];
  const part = doc.parts[0];
  doc.parts = Array.from({ length: L.LIMITS.prepared / 8192 + 1 }, () => [part[0], part[1]]);
  m.revision_id = L.revisionIdentity(m);
  L.atomicJson(path.join(dir, 'manifest.json'), m);
  let checked = false;
  await assert.rejects(checkRevision(dir, null, async () => { checked = true; }), /prepared size limit exceeded/);
  assert.equal(checked, false);
});

test('the offline probe refuses a compact revision folder and names the input to give instead', async t => {
  const { run } = require('./e2e/design_library_probe.cjs');
  const { chromium } = require('playwright');
  const { dir } = await fixture.compactRevision(scratch(t), { flow: false });
  t.mock.method(chromium, 'launch', async () => { throw new Error('the browser was started'); });
  await assert.rejects(run(['--dir', dir, '--out', path.join(scratch(t), 'out')]), error => {
    assert.match(error.message, /--dir is a compact revision/);
    assert.match(error.message, /give its source as --drop, or the plain folder that `record --revision` writes/);
    return true;
  });
  assert.equal(chromium.launch.mock.callCount(), 0);
});
