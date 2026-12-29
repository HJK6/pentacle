'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const library = require('../lib/design_library.cjs');
const { run } = require('../scripts/design-library.cjs');
const fixture = require('./fixtures/design_library.cjs');

// On APFS, distinct inodes may share blocks. Ordinary file sizes do not show this.
function cloneIds(files) {
  const probe = `
import ctypes, errno, os, struct, sys
get = ctypes.CDLL(None, use_errno=True).getattrlist
attrs = struct.pack('=HHIIIII', 5, 0, 0, 0, 0, 0, 0x100)  # ATTR_CMNEXT_CLONEID
for file in sys.argv[1:]:
    data = ctypes.create_string_buffer(12)
    if get(os.fsencode(file), attrs, data, len(data), 0x20):
        if ctypes.get_errno() == errno.ENOTSUP:
            print(0)
            continue
        raise OSError(ctypes.get_errno(), 'getattrlist')
    print(struct.unpack('=IQ', data.raw)[1])
`;
  return execFileSync(process.env.PENTACLE_PYTHON || 'python3', ['-c', probe, ...files], { encoding: 'utf8' }).trim().split('\n');
}

for (const storage of ['plain', 'shared-data.v1']) {
  test('editing two Design pages preserves independent revisions with shared unchanged data: ' + storage, async t => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'revision-storage-'));
    t.after(() => fs.rmSync(root, { recursive: true, force: true }));
    const drop = path.join(root, 'drop'), dest = path.join(root, 'library');
    const { hooks } = fixture.browser();
    hooks.readQuestions = () => [];
    const picture = '<img src="data:image/png;base64,' + 'A'.repeat(32768) + '">';
    async function publish(label) {
      const views = { a: fixture.page('A ' + label + picture), b: fixture.page('B ' + label + picture), c: fixture.page('C ' + picture) };
      fixture.pages(drop, { views, designs: [{ id: 'main', title: 'Main', nodes: Object.keys(views).map((view, i) =>
        ({ type: 'screen', view, x: i * 900, y: 0 })) }] });
      const result = await run(['publish', '--drop', drop, '--staging', path.join(root, 'stage'), '--library', dest,
        '--out', path.join(root, label), ...(storage === 'plain' ? [] : ['--storage', storage])], hooks);
      return library.createLibraryReader(dest).revision('example', result.revision_id);
    }
    const old = await publish('first'), next = await publish('second');
    const previous = new Map(old.manifest.files.map(f => [f.path, f.sha256]));
    const same = next.manifest.files.filter(f => previous.get(f.path) === f.sha256);
    for (const file of ['source/a.html', 'source/b.html']) {
      assert.notEqual(library.hashFile(path.join(old.dir, file)), library.hashFile(path.join(next.dir, file)));
    }
    assert.ok(same.some(f => f.path === 'source/c.html'));
    const pairs = same.map(f => [old, next].map(r => path.join(r.dir, f.path)));
    for (const [a, b] of pairs) assert.notEqual(fs.statSync(a).ino, fs.statSync(b).ino, 'no writable hard links');
    if (process.platform === 'darwin') {
      const control = path.join(root, 'control');
      const file = path.join(old.dir, 'source/c.html');
      execFileSync('/bin/cp', ['-c', file, control]);
      const [a, b] = cloneIds([file, control]);
      if (a === b && a !== '0') {
        const ids = cloneIds(pairs.flat());
        const shared = same.filter((_, i) => ids[2 * i] === ids[2 * i + 1]);
        const bytes = files => files.reduce((sum, f) => sum + f.size, 0);
        t.diagnostic(`shared ${bytes(shared)} of ${bytes(same)} unchanged bytes across ${same.length} files`);
        assert.equal(shared.length, same.length);
      } else t.diagnostic('Volume did not clone the control file');
    }
    for (const revision of [old, next]) {
      library.rollback({ library: dest, project: 'example', revision: revision.manifest.revision_id });
      assert.equal(library.createLibraryReader(dest).selected('example').dir, revision.dir);
    }
    fs.chmodSync(path.join(next.dir, 'source/c.html'), 0o600);
    fs.writeFileSync(path.join(next.dir, 'source/c.html'), 'changed in place');
    assert.throws(() => library.verifyRevision(next.dir), /mismatch/);
    library.rollback({ library: dest, project: 'example', revision: old.manifest.revision_id });
    fs.rmSync(next.dir, { recursive: true });
    assert.equal(library.createLibraryReader(dest).selected('example').manifest.revision_id, old.manifest.revision_id);
  });
}

test('publication keeps its staged bytes if sync removes the previous selection during installation', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'revision-fallback-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const dest = path.join(root, 'library');
  const first = await fixture.revision(path.join(root, 'first'));
  const second = await fixture.revision(path.join(root, 'second'), { html: fixture.HTML.replace('Fixture design', 'Edited design') });
  library.publishRevision({ dir: first.dir, library: dest });
  const old = library.createLibraryReader(dest).selected('example');
  assert.ok(old.manifest.files.some(f => second.manifest.files.some(g => g.path === f.path && g.sha256 === f.sha256)));
  await library.publishCheckedRevision({ dir: second.dir, library: dest }, fixture.browser().hooks.checkParity, () => {
    fs.rmSync(old.dir, { recursive: true });
  });
  assert.equal(library.createLibraryReader(dest).selected('example').manifest.revision_id, second.manifest.revision_id);
});
