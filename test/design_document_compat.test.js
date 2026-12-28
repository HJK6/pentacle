'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const L = require('../lib/design_library.cjs');
const fixture = require('./fixtures/design_library.cjs');

function scratch(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'design-reader-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return root;
}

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
