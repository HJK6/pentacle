'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const L = require('../lib/design_library.cjs');
const P = require('../lib/design_prepare.cjs');
const { DESIGN_FRAME_NAME } = require('../lib/design_frame.cjs');
const fixture = require('./fixtures/design_library.cjs');
function scratch(t) { const root = fs.mkdtempSync(path.join(os.tmpdir(), 'gallery-unit-')); t.after(() => fs.rmSync(root, { recursive: true, force: true })); return root; }

test('canonical hashing and path admission reject ambiguous filesystem names', () => {
  assert.equal(L.canonical({ b: 1, a: [2, 3] }), '{"a":[2,3],"b":1}');
  for (const p of ['../a', '/a', 'C:/a', 'a\\b', 'a//b', 'a/./b', 'a/../b', 'a\u0000b', 'a./b', 'a /b']) assert.throws(() => L.safePath(p), /invalid relative path/);
  assert.equal(L.safePath('views/My design.html'), 'views/My design.html');
});
test('drop verifies the exact bytes and rejects schema, duplicates, sizes and invented approval', t => {
  const root = scratch(t); const descriptor = fixture.drop(path.join(root, 'drop')); const actual = L.inventory(path.join(root, 'drop/payload'));
  assert.doesNotThrow(() => L.validateDrop(descriptor, actual));
  for (const mutate of [d => d.schema = 'other', d => d.files.push(d.files[0]), d => d.files[0].sha256 = '0'.repeat(64), d => d.files[0].size++, d => d.files[0].size = L.LIMITS.file + 1, d => d.views[0].approval_ref = true, d => d.views[0].entry = 'absent.html', d => d.missing_paths = ['absent.html'], d => d.files[0].path = 'run.exe']) {
    const copy = structuredClone(descriptor); mutate(copy); assert.throws(() => L.validateDrop(copy, actual));
  }
});
test('import preserves originals, produces stable input identity and refuses symlinks/case collisions', t => {
  const root = scratch(t), drop = path.join(root, 'drop'); fixture.drop(drop);
  const options = { drop, staging: path.join(root, 'staging') }, a = L.importDrop(options), b = L.importDrop(options);
  assert.equal(a.input_id, b.input_id); assert.deepEqual(L.inventory(path.join(a.dir, 'source')), L.inventory(path.join(drop, 'payload')));
  fs.symlinkSync('index.html', path.join(drop, 'payload/link.html')); assert.throws(() => L.importDrop(options), /symlink/); fs.unlinkSync(path.join(drop, 'payload/link.html'));
  // Descriptor case collisions are portable even on a case-insensitive host.
  const descriptor = L.readJson(path.join(drop, 'drop.json')); descriptor.files.push({ ...descriptor.files[0], path: 'INDEX.html' }); L.atomicJson(path.join(drop, 'drop.json'), descriptor);
  assert.throws(() => L.importDrop(options), /colliding/);
});
test('ZIP traversal and symlink entries fail before any payload is extracted', t => {
  const root = scratch(t);
  for (const [name, kind] of [['../escape.html', 'file'], ['index.html', 'link']]) {
    const zip = path.join(root, kind + '.zip'), dest = path.join(root, kind);
    execFileSync(process.env.PENTACLE_PYTHON || 'python3', ['-c', "import zipfile,sys; z=zipfile.ZipFile(sys.argv[1],'w'); i=zipfile.ZipInfo(sys.argv[2]); i.external_attr=(0o120777<<16) if sys.argv[3]=='link' else 0; z.writestr(i,'target')", zip, name, kind]);
    assert.throws(() => L.extractZip(zip, dest)); assert.equal(fs.existsSync(dest), false);
  }
});
test('preparation inlines assets, compiles ordered JSX, installs CSP/storage and never changes source', async t => {
  const root = scratch(t), source = path.join(root, 'source'); fs.mkdirSync(source);
  fs.writeFileSync(path.join(source, 'picture.png'), fixture.PNG);
  const html = '<html><head><style>body{background-image:url(picture.png)}</style></head><body><img src="picture.png"><script>window.order=[1]</script><script type="text/babel">window.order.push(2);window.example=<div>example</div>;</script></body></html>';
  fs.writeFileSync(path.join(source, 'index.html'), html);
  const result = await P.prepareDocument({ sourceRoot: source, entry: 'index.html' });
  assert.match(result.html, /sandbox|Content-Security-Policy/); assert.match(result.html, /connect-src 'none'/); assert.match(result.html, /data:image\/png;base64/); assert.match(result.html, /React.createElement/); assert.ok(result.html.indexOf('order=[1]') < result.html.indexOf('order.push(2)'));
  assert.equal(fs.readFileSync(path.join(source, 'index.html'), 'utf8'), html);
});
test('unresolved assets, unmocked Claude calls and dynamic navigation fail preparation', async t => {
  const root = scratch(t); fs.mkdirSync(path.join(root, 'source'));
  for (const html of ['<img src="missing.png">', '<script>window.claude.complete({})</script>', '<script>window.open("https://example.invalid")</script>', '<script>location.href="https://example.invalid"</script>', '<script>fetch("https://example.invalid")</script>', '<script>import("module.js")</script>']) {
    fs.writeFileSync(path.join(root, 'source/index.html'), html); await assert.rejects(P.prepareDocument({ sourceRoot: path.join(root, 'source'), entry: 'index.html' }));
  }
});
test('pinned dependency bytes and adapters are required and hash-bound', async t => {
  const root = scratch(t), source = path.join(root, 'source'); fs.mkdirSync(source);
  fs.writeFileSync(path.join(source, 'index.html'), '<script src="https://example.invalid/library.js"></script>');
  const asset = path.join(root, 'library.js'); fs.writeFileSync(asset, 'window.fixture=1');
  const profile = { assets: { 'https://example.invalid/library.js': { path: asset, sha256: L.sha256(fs.readFileSync(asset)), version: '1', license: 'MIT' } } };
  assert.match((await P.prepareDocument({ sourceRoot: source, entry: 'index.html', profile })).html, /fixture=1/);
  fs.writeFileSync(asset, 'window.fixture=2'); await assert.rejects(P.prepareDocument({ sourceRoot: source, entry: 'index.html', profile }), /hash/);
});
test('publication, idempotent reuse and rollback preserve verified pointers', async t => {
  const root = scratch(t), library = path.join(root, 'library');
  const a = await fixture.revision(path.join(root, 'a')); const first = L.publishRevision({ dir: a.dir, library });
  assert.equal(first.current, true); assert.equal(L.publishRevision({ dir: a.dir, library }).reused, true);
  const b = await fixture.revision(path.join(root, 'b'), { html: fixture.HTML.replace('Fixture design', 'Edited design') }); L.publishRevision({ dir: b.dir, library });
  assert.notEqual(a.manifest.revision_id, b.manifest.revision_id);
  L.rollback({ library, project: 'example', revision: a.manifest.revision_id });
  assert.equal(L.createLibraryReader(library).selected('example').manifest.revision_id, a.manifest.revision_id);
});
test('partial transfers retain previous verified revision; incomplete drafts never replace current', async t => {
  const root = scratch(t), library = path.join(root, 'library'), a = await fixture.revision(path.join(root, 'a'));
  L.publishRevision({ dir: a.dir, library }); const reader = L.createLibraryReader(library); assert.equal(reader.selected('example').sync, 'verified');
  L.atomicJson(path.join(library, 'projects/example/current.json'), { schema: 'design-current.v1', project_id: 'example', revision_id: 'f'.repeat(64) });
  const pending = reader.selected('example'); assert.equal(pending.sync, 'pending'); assert.equal(pending.manifest.revision_id, a.manifest.revision_id);
  L.rollback({ library, project: 'example', revision: a.manifest.revision_id });
  const draft = await fixture.revision(path.join(root, 'draft'), { complete: false }); const result = L.publishRevision({ dir: draft.dir, library });
  assert.equal(result.current, false); assert.equal(reader.selected('example').manifest.revision_id, a.manifest.revision_id);
});
test('changed, missing or extra derived bytes and symlink substitutions refuse serving', async t => {
  const root = scratch(t), a = await fixture.revision(root), shot = path.join(a.dir, 'screenshots/home.png');
  fs.writeFileSync(shot, Buffer.from('corrupt')); assert.throws(() => L.verifyRevision(a.dir), /mismatch/);
  fs.writeFileSync(shot, fixture.PNG); assert.doesNotThrow(() => L.verifyRevision(a.dir));
  fs.writeFileSync(path.join(a.dir, 'unexpected.txt'), 'extra'); assert.throws(() => L.verifyRevision(a.dir), /unlisted/); fs.unlinkSync(path.join(a.dir, 'unexpected.txt'));
  fs.unlinkSync(shot); fs.symlinkSync(path.join(root, 'drop-example/payload/index.html'), shot); assert.throws(() => L.verifyRevision(a.dir), /symlink/);
});
test('configured real private drop validates without copying it into the repository', { skip: !process.env.PENTACLE_TEST_DESIGN_DROP }, t => {
  const root = scratch(t); const result = L.importDrop({ drop: process.env.PENTACLE_TEST_DESIGN_DROP, staging: root });
  assert.ok(result.manifest.views.length); assert.ok(result.manifest.provenance.files.length);
});
test('a source edit invalidates inherited approval evidence and cannot publish through a symlinked project parent', async t => {
  const root = scratch(t), library = path.join(root, 'library');
  const original = await fixture.revision(path.join(root, 'original'), { approvalRef: 'evidence:approved-original' }); L.publishRevision({ dir: original.dir, library });
  const edited = path.join(root, 'edited'); fixture.drop(edited, { html: fixture.HTML.replace('Fixture design', 'Edited design'), approvalRef: 'evidence:approved-original' });
  const candidate = L.importDrop({ drop: edited, staging: path.join(root, 'staging'), library });
  assert.equal(candidate.manifest.views[0].approval_ref, null); assert.equal(candidate.manifest.views[0].approval_stale_ref, 'evidence:approved-original'); assert.equal(candidate.manifest.approval_refs.length, 0);
  const unsafe = path.join(root, 'unsafe'), outside = path.join(root, 'outside'); fs.mkdirSync(unsafe); fs.mkdirSync(outside); fs.symlinkSync(outside, path.join(unsafe, 'projects'));
  assert.throws(() => L.publishRevision({ dir: original.dir, library: unsafe }), /unsafe publication/); assert.equal(fs.readdirSync(outside).length, 0);
});
test('nested transfer/conflict files do not hide canonical content and conflicts are visible', async t => {
  const root = scratch(t), library = path.join(root, 'library'), r = await fixture.revision(root);
  L.publishRevision({ dir: r.dir, library }); const reader = L.createLibraryReader(library); reader.selected('example');
  const source = path.join(library, 'projects/example/revisions', r.manifest.revision_id, 'source');
  fs.writeFileSync(path.join(source, '.syncthing.index.html.tmp'), 'partial');
  fs.writeFileSync(path.join(source, 'index.sync-conflict-20261108-123000-DEVICE.html'), 'conflicting copy');
  const catalog = reader.catalog(); assert.equal(catalog.projects[0].manifest?.revision_id, r.manifest.revision_id); assert.equal(catalog.projects[0].sync, 'conflict');
  fs.chmodSync(path.join(source, 'index.html'), 0o644); // owned corruption fixture only
  fs.writeFileSync(path.join(source, 'index.html'), 'canonical corruption'); assert.equal(reader.selected('example').manifest, null, 'canonical corruption must still refuse serving');
});
test('a declared missing image is indexed as an incomplete draft and never selects current', async t => {
  const root = scratch(t), library = path.join(root, 'library'), current = await fixture.revision(path.join(root, 'current')); L.publishRevision({ dir: current.dir, library });
  const source = path.join(root, 'missing'); const d = fixture.drop(source, { complete: false }); fs.unlinkSync(path.join(source, 'payload/index.html'));
  d.files = []; d.missing_paths = ['missing.png']; d.views[0].entry = 'missing.png'; L.atomicJson(path.join(source, 'drop.json'), d);
  const imported = L.importDrop({ drop: source, staging: path.join(root, 'staging') }); const prepared = await P.prepareRevision(imported.dir);
  assert.equal(prepared.views[0].compatibility.status, 'incomplete'); assert.match(prepared.views[0].compatibility.reason, /missing\.png/);
  L.finalize(imported.dir); assert.equal(L.publishRevision({ dir: imported.dir, library }).current, false); assert.equal(L.createLibraryReader(library).selected('example').manifest.revision_id, current.manifest.revision_id);
});

test('boards resolve placed and loose screens while preserving the author’s step order', t => {
  const root = scratch(t), descriptor = fixture.drop(path.join(root, 'drop'));
  const view = descriptor.views[0];
  descriptor.views.push(
    { ...view, id: 'prototype', title: 'Prototype', variant: 'prototype' },
    { ...view, id: 'detail', title: 'Details', viewport: { width: 390, height: 844 } }
  );
  descriptor.designs = [{ id: 'journey', title: 'Journey', nodes: [
    { type: 'screen', view: 'home', x: -200, y: 50, title: 'Beginning' },
    { type: 'section', title: 'Start', x: -300, y: 0, w: 1000, h: 720 },
    { type: 'screen', view: 'detail' },
    { type: 'arrow', from: 'home', to: 'detail', label: 'Continue' },
    { type: 'note', text: 'Choose an option.', x: 0, y: 740, w: 400 },
    { type: 'screen', view: 'prototype' },
  ] }];
  const actual = L.inventory(path.join(root, 'drop/payload'));
  L.validateDrop(descriptor, actual);
  const [design] = L.resolveDesigns(descriptor);
  assert.equal(design.id, 'journey');
  const screens = design.nodes.filter(node => node.type === 'screen');
  assert.deepEqual(screens.map(node => node.view), ['home', 'detail', 'prototype']);
  assert.deepEqual(screens.map(({ x, y, w, h, title }) => ({ x, y, w, h, title })), [
    { x: -200, y: 50, w: 800, h: 600, title: 'Beginning' },
    { x: 0, y: 2460, w: 390, h: 844, title: 'Details' },
    { x: 0, y: 1480, w: 800, h: 600, title: 'Prototype' },
  ]);
  assert.deepEqual(design.nodes.find(node => node.type === 'arrow'), descriptor.designs[0].nodes[3]);
  assert.equal(descriptor.designs[0].nodes[2].x, undefined);
});

test('derived boards have stable IDs across legacy names and mixed explicit boards', t => {
  const root = scratch(t), descriptor = fixture.drop(path.join(root, 'drop'));
  const view = descriptor.views[0];
  const groups = ['Example', 'a b', 'a-b', '!!!', 'x'.repeat(120), 'É'];
  descriptor.views.push(...groups.map((group, index) => ({ ...view, id: 'v-' + index, group })));
  descriptor.views.push(
    { ...view, id: 'flow', group: 'a b', variant: 'flow-02' },
    { ...view, id: 'proto', group: 'a b', variant: 'prototype' },
    { ...view, id: 'other-flow', group: 'a b', variant: 'flow-01' }
  );
  const actual = L.inventory(path.join(root, 'drop/payload'));
  const initial = L.resolveDesigns(descriptor);
  assert.equal(initial.length, groups.length + 1);
  assert.equal(new Set(initial.map(design => design.id)).size, initial.length);
  assert.ok(initial.every(design => L.ID.test(design.id)));
  assert.equal(initial.filter(design => design.title === 'Example').length, 2);
  const space = initial.find(design => design.title === 'a b');
  assert.equal(space.id, 'group-' + L.sha256('a b'));
  assert.deepEqual(space.nodes.map(node => node.view), ['proto', 'other-flow', 'flow', 'v-1']);
  descriptor.designs = [{ id: 'explicit', title: 'Explicit', nodes: [{ type: 'screen', view: 'v-0' }] }];
  L.validateDrop(descriptor, actual);
  const mixed = L.resolveDesigns(descriptor);
  assert.ok(mixed.some(design => design.id === 'explicit'));
  assert.equal(mixed.find(design => design.title === 'a b').id, space.id);
  assert.equal(mixed.filter(design => design.title === 'Example').length, 1);
  descriptor.designs[0].id = 'group-' + L.sha256('Example');
  assert.throws(() => L.validateDrop(descriptor, actual), /group-.*Example/);
});

test('invalid boards identify the design and node', t => {
  const root = scratch(t), descriptor = fixture.drop(path.join(root, 'drop'));
  descriptor.designs = [{ id: 'journey', title: 'Journey', nodes: [{ type: 'screen', view: 'home' }] }];
  const actual = L.inventory(path.join(root, 'drop/payload'));
  for (const [node, message] of [
    [{ type: 'video' }, /journey.*node 2.*type/],
    [{ type: 'screen', view: 'flow-only' }, /journey.*node 2.*unknown view/],
    [{ type: 'screen', view: 'home' }, /journey.*node 2.*repeated view/],
    [{ type: 'note', text: 'x'.repeat(401), x: 0, y: 0, w: 10 }, /journey.*node 2.*text/],
    [{ type: 'section', title: 'Part', x: 100001, y: 0, w: 10, h: 10 }, /journey.*node 2.*position/],
    [{ type: 'arrow', from: 'home', to: 'unknown' }, /journey.*node 2.*ends/],
  ]) {
    const copy = structuredClone(descriptor);
    copy.designs[0].nodes.push(node);
    assert.throws(() => L.validateDrop(copy, actual), message);
  }
  const first = descriptor.designs[0].nodes[0];
  first.x = 1;
  assert.throws(() => L.validateDrop(descriptor, actual), /journey.*node 1.*both/);
  delete first.x;
  descriptor.designs.push({ ...descriptor.designs[0], nodes: [] });
  assert.throws(() => L.validateDrop(descriptor, actual), /journey.*duplicate design id/);
});

test('phone-only loose frames occupy rows of five', () => {
  const descriptor = { project_id: 'example', title: 'Example', views: Array.from({ length: 6 }, (_, index) => ({
    id: 'v-' + index, title: 'Screen ' + index, viewport: { width: 390, height: 844 }, surface: 'mobile',
  })) };
  const [design] = L.resolveDesigns(descriptor);
  assert.deepEqual(design.nodes.map(({ x, y }) => [x, y]), [[0, 0], [650, 0], [1300, 0], [1950, 0], [2600, 0], [0, 1164]]);
});

test('board command checks overlapping and mixed layout without publishing', async t => {
  const root = scratch(t), drop = path.join(root, 'drop'), descriptor = fixture.drop(drop);
  descriptor.views.push(...['second', 'third'].map(id => ({ ...descriptor.views[0], id })));
  descriptor.designs = [{ id: 'journey', title: 'Journey', nodes: [
    { type: 'screen', view: 'home', x: 0, y: 0 },
    { type: 'screen', view: 'second', x: 1, y: 1 },
    { type: 'screen', view: 'third' },
  ] }];
  L.atomicJson(path.join(drop, 'drop.json'), descriptor);
  const { run } = require('../scripts/design-library.cjs');
  const result = await run(['board', '--drop', drop]);
  assert.ok(result.warnings.some(message => /home.*second.*overlap/.test(message)));
  assert.ok(result.warnings.some(message => /third.*unplaced/.test(message)));
  assert.equal(result.designs[0].id, 'journey');
  delete descriptor.designs;
  L.atomicJson(path.join(drop, 'drop.json'), descriptor);
  assert.equal((await run(['board', '--drop', drop])).warnings.length, 0);
});

test('the prepared keys shim only forwards navigation outside editable controls', async t => {
  const root = scratch(t);
  fs.writeFileSync(path.join(root, 'index.html'), '<button id="canvas">Screen</button><input id="editor"><div id="note" contenteditable><span id="inside">Note</span></div>');
  const result = await P.prepareDocument({ sourceRoot: root, entry: 'index.html' });
  const { JSDOM } = require('jsdom');
  const posted = [];
  const dom = new JSDOM(result.html, {
    runScripts: 'dangerously',
    beforeParse(window) {
      window.name = DESIGN_FRAME_NAME;
      window.parent = { postMessage: (...args) => posted.push(args) };
    },
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  function key(id, value, options = {}) {
    const event = new window.KeyboardEvent('keydown', { key: value, bubbles: true, cancelable: true, ...options });
    window.document.querySelector('#' + id).dispatchEvent(event);
    return event.defaultPrevented;
  }
  assert.equal(key('canvas', 'ArrowRight'), true);
  assert.equal(key('canvas', 'Escape'), true);
  assert.equal(key('editor', 'ArrowLeft'), false);
  assert.equal(key('inside', 'ArrowDown'), false);
  assert.equal(key('canvas', 'A'), false);
  assert.equal(key('canvas', 'Escape', { isComposing: true }), false);
  assert.equal(key('canvas', 'ArrowLeft', { altKey: true }), false);
  assert.deepEqual(posted, [['ArrowRight', '*'], ['Escape', '*']]);
});

test('stored revisions recheck board structure and board-only edits change the input identity', async t => {
  const root = scratch(t), drop = path.join(root, 'drop');
  const descriptor = fixture.drop(drop);
  descriptor.designs = [{ id: 'example-board', title: 'Board', nodes: [{ type: 'screen', view: 'home' }] }];
  L.atomicJson(path.join(drop, 'drop.json'), descriptor);
  const options = { drop, staging: path.join(root, 'staging') };
  const first = L.importDrop(options);
  descriptor.designs[0].nodes[0].x = 100;
  descriptor.designs[0].nodes[0].y = 200;
  L.atomicJson(path.join(drop, 'drop.json'), descriptor);
  const second = L.importDrop(options);
  assert.notEqual(first.input_id, second.input_id);
  const recorded = await fixture.revision(path.join(root, 'recorded'), {
    configure: (source) => { source.designs = descriptor.designs; },
  });
  const file = path.join(recorded.dir, 'manifest.json');
  const invalid = L.readJson(file);
  invalid.provenance.designs[0].nodes.push({ type: 'arrow', from: 'home', to: 'unknown' });
  invalid.revision_id = L.revisionIdentity(invalid);
  L.atomicJson(file, invalid);
  assert.throws(() => L.verifyRevision(recorded.dir), /example-board.*node 2.*ends/);
});

test('an unnamed legacy gallery frame keeps ordinary key behavior', async t => {
  const root = scratch(t);
  fs.writeFileSync(path.join(root, 'index.html'), '<main>Scrollable prototype</main>');
  const { html } = await P.prepareDocument({ sourceRoot: root, entry: 'index.html' });
  const { JSDOM } = require('jsdom');
  const forwarded = [];
  const { window } = new JSDOM(html, {
    runScripts: 'dangerously',
    beforeParse(frame) { frame.parent = { postMessage: (...args) => forwarded.push(args) }; },
  });
  t.after(() => window.close());
  const key = new window.KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true, cancelable: true });
  window.document.querySelector('main').dispatchEvent(key);
  assert.equal(key.defaultPrevented, false);
  assert.deepEqual(forwarded, []);
});

test('Design send preview resolves the current verified board or a named screen', async t => {
  const root = scratch(t), library = path.join(root, 'library');
  const record = await fixture.revision(root, { configure(descriptor) {
    descriptor.views.push({ ...descriptor.views[0], id: 'phone', title: 'Phone' });
    descriptor.designs = [{
      id: 'orders', title: 'Orders',
      nodes: [{ type: 'screen', view: 'phone' }, { type: 'screen', view: 'home' }],
    }];
  } });
  L.publishRevision({ dir: record.dir, library });
  const resolve = (...flags) => require('../scripts/design-library.cjs').run(
    ['link-preview', '--library', library, '--project', 'example', '--design', ...flags]);
  const board = await resolve('orders');
  assert.deepEqual(board.dashboard_link.target, { project_id: 'example', design_id: 'orders' });
  assert.equal(board.dashboard_link.title, 'Orders');
  assert.equal(board.dashboard_link.revision_id, record.manifest.revision_id);
  assert.equal(path.basename(board.path), 'phone.png');
  assert.equal(board.sha256, L.sha256(fixture.PNG));
  const screen = await resolve('orders', '--view', 'home');
  assert.equal(screen.dashboard_link.target.view_id, 'home');
  assert.equal(screen.dashboard_link.title, 'Home');
  assert.equal(path.basename(screen.path), 'home.png');
  await assert.rejects(resolve('unknown'), /Design board was not found/);
  await assert.rejects(resolve('orders', '--view', 'unavailable'), /Design screen was not found/);
  fs.writeFileSync(screen.path, 'changed fixture');
  await assert.rejects(resolve('orders'), /No verified current revision/);
});

test('Design board screens resolve in board order from one verified revision', async t => {
  const root = scratch(t), library = path.join(root, 'library');
  const record = await fixture.revision(root, { configure(descriptor) {
    descriptor.views.push({ ...descriptor.views[0], id: 'phone', title: 'Phone', viewport: { width: 390, height: 844 } },
      { ...descriptor.views[0], id: 'flow', title: 'Flow', variant: 'prototype' });
    descriptor.designs = [{
      id: 'orders', title: 'Orders',
      nodes: [{ type: 'screen', view: 'phone' }, { type: 'screen', view: 'flow' }, { type: 'screen', view: 'home', title: 'Start' }],
    }];
  } });
  L.publishRevision({ dir: record.dir, library });
  const resolve = (...flags) => require('../scripts/design-library.cjs').run(
    ['board-screens', '--library', library, '--project', 'example', '--design', ...flags]);
  const board = await resolve('orders');
  assert.equal(board.revision_id, record.manifest.revision_id);
  assert.deepEqual(board.screens.map(screen => screen.view_id), ['phone', 'home']);
  assert.equal(board.total, 2);
  assert.deepEqual(board.screens.map(screen => [screen.title, screen.w, screen.h]), [['Phone', 390, 844], ['Start', 800, 600]]);
  assert.equal(board.screens[0].sha256, L.sha256(fixture.PNG));
  assert.equal(path.basename(board.screens[0].path), 'phone.png');
  const named = await resolve('orders', '--views', 'home,flow');
  assert.deepEqual(named.screens.map(screen => screen.view_id), ['home', 'flow']);
  await assert.rejects(resolve('unknown'), /Design board was not found/);
  await assert.rejects(resolve('orders', '--views', 'home,unavailable'), /Design screen was not found/);
  fs.writeFileSync(board.screens[0].path, 'changed fixture');
  await assert.rejects(resolve('orders'), /No verified current revision/);
});

// Incremental publish: `publish` runs for real with the browser work faked, and
// PENTACLE_CHROME names nothing so an unexpected browser launch fails the test.
const R = require('../lib/design_record.cjs');
const { run } = require('../scripts/design-library.cjs');
const tick = () => new Promise(resolve => setTimeout(resolve, 5));
function lab(t) {
  const root = scratch(t), chrome = process.env.PENTACLE_CHROME;
  process.env.PENTACLE_CHROME = '/nonexistent/chrome';
  t.after(() => { if (chrome === undefined) delete process.env.PENTACLE_CHROME; else process.env.PENTACLE_CHROME = chrome; });
  const x = { root, library: path.join(root, 'library'), drop: path.join(root, 'drop'), fake: fixture.browser(), n: 0 };
  x.fake.hooks.readQuestions = () => [];
  // Each call is a new publish; the pause keeps timestamps and history order distinct.
  x.publishDrop = async (drop, ...flags) => { await tick(); return run(['publish', '--drop', drop, '--staging', path.join(root, 'staging'), '--library', x.library, '--out', path.join(root, 'evidence-' + (++x.n)), ...flags], x.fake.hooks); };
  x.publish = (...flags) => x.publishDrop(x.drop, ...flags);
  x.write = (name, text) => { fs.writeFileSync(path.join(x.drop, 'payload', name), text); return run(['reindex', '--drop', x.drop]); };
  x.edit = change => { const file = path.join(x.drop, 'drop.json'), descriptor = L.readJson(file); change(descriptor); L.atomicJson(file, descriptor); };
  x.cli = (command, ...flags) => run([command, '--library', x.library, '--project', 'example', ...flags], x.fake.hooks);
  x.reader = () => L.createLibraryReader(x.library);
  x.revision = id => x.reader().revision('example', id);
  x.revisions = () => fs.readdirSync(path.join(x.library, 'projects/example/revisions')).filter(name => L.HASH.test(name));
  x.receipts = () => L.readJson(path.join(root, 'evidence-' + x.n, 'recording-receipt.json')).receipts;
  x.dates = () => Object.fromEntries(x.reader().catalog().projects[0].designs.map(design => [design.id, design.changed_at]));
  return x;
}
const png = (x, id, view) => fs.readFileSync(path.join(x.revision(id).dir, 'screenshots', view + '.png'));
const threeBoards = views => ({ views, designs: [{ id: 'main', title: 'Main', nodes: Object.keys(views).map((view, index) => ({ type: 'screen', view, x: index * 900, y: 0 })) }] });

test('a publish that changes only titles or board layout opens no page and reuses every picture', async t => {
  const x = lab(t); fixture.pages(x.drop, threeBoards({ a: fixture.page('A'), b: fixture.page('B'), c: fixture.page('C') }));
  const first = await x.publish();
  assert.deepEqual(first.counts, { captured: 3, reused: 0 }); assert.deepEqual(x.fake.captured.toSorted(), ['a', 'b', 'c']);
  x.edit(d => { d.views[0].title = 'Renamed screen'; d.designs[0].title = 'Renamed board'; });
  const second = await x.publish();
  assert.deepEqual(second.counts, { captured: 0, reused: 3 }); assert.equal(x.fake.captured.length, 3, 'no page was opened');
  assert.deepEqual(x.receipts().map(r => r.status), ['reused', 'reused', 'reused']);
  assert.notEqual(second.revision_id, first.revision_id);
  for (const view of ['a', 'b', 'c']) assert.deepEqual(png(x, second.revision_id, view), png(x, first.revision_id, view));
  const recorded = x.revision(second.revision_id).manifest.views[0];
  assert.equal(recorded.generated.reused_from, first.revision_id); assert.match(recorded.generated.capture_key, /^[a-f0-9]{64}$/);
  assert.equal(recorded.compatibility.status, 'offline-interactive'); assert.match(recorded.compatibility.reason, /capture passed/);
  x.edit(d => { d.designs[0].nodes[1].x = 1200; });
  const third = await x.publish();
  assert.deepEqual(third.counts, { captured: 0, reused: 3 }); assert.equal(x.revision(third.revision_id).manifest.views[1].generated.reused_from, second.revision_id, 'the newest picture is reused');
  assert.equal(x.fake.captured.length, 3);
});

test('a changed screen is captured alone, and a changed shared script captures every screen using it', async t => {
  const x = lab(t), shared = '<script src="shared.js"></script>';
  fixture.pages(x.drop, { views: { a: fixture.page('A') + shared, b: fixture.page('B') + shared, c: fixture.page('C') + shared, d: fixture.page('D') }, files: { 'shared.js': 'window.shared=1' } });
  assert.deepEqual((await x.publish()).counts, { captured: 4, reused: 0 });
  await x.write('d.html', fixture.page('D edited'));
  assert.deepEqual((await x.publish()).counts, { captured: 1, reused: 3 }); assert.deepEqual(x.fake.captured.slice(4), ['d']);
  await x.write('shared.js', 'window.shared=2');
  assert.deepEqual((await x.publish()).counts, { captured: 3, reused: 1 }); assert.deepEqual(x.fake.captured.slice(5).toSorted(), ['a', 'b', 'c']);
});

test('a changed viewport, ready selector, browser or launch hash forces a capture', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('A'), b: fixture.page('B') } });
  await x.publish();
  x.edit(d => { d.views[0].viewport = { width: 810, height: 600 }; });
  assert.deepEqual((await x.publish()).counts, { captured: 1, reused: 1 }); assert.equal(x.fake.captured.at(-1), 'a');
  x.edit(d => { d.views[1].ready_selector = 'h1'; });
  assert.deepEqual((await x.publish()).counts, { captured: 1, reused: 1 }); assert.equal(x.fake.captured.at(-1), 'b');
  for (const field of ['browser_sha256', 'launch_sha256']) {
    x.fake.profile[field] = field[0].repeat(64);
    assert.deepEqual((await x.publish()).counts, { captured: 2, reused: 0 }, field);
  }
  const profile = { recorder_sha256: '1'.repeat(64), playwright: '1.0.0', capture: { browser_sha256: '2'.repeat(64), launch_sha256: '3'.repeat(64) } };
  const view = { viewport: { width: 800, height: 600 } }, key = L.captureKey(profile, view, '4'.repeat(64));
  for (const changed of [{ ...profile, recorder_sha256: '5'.repeat(64) }, { ...profile, playwright: '1.0.1' }, { ...profile, capture: { ...profile.capture, browser_sha256: '6'.repeat(64) } }, { ...profile, capture: { ...profile.capture, launch_sha256: '7'.repeat(64) } }]) assert.notEqual(L.captureKey(changed, view, '4'.repeat(64)), key);
  assert.notEqual(L.captureKey(profile, view, '8'.repeat(64)), key);
  assert.notEqual(L.captureKey(profile, { ...view, ready_selector: 'main' }, '4'.repeat(64)), key);
  assert.equal(L.captureKey(profile, { ...view, ready_selector: 'body' }, '4'.repeat(64)), key);
});

test('a tampered capture key fails verification and a picture that no longer matches its manifest is not reused', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('A') } });
  const { revision_id } = await x.publish(), prior = x.revision(revision_id);
  const copy = path.join(x.root, 'copy'); fs.cpSync(prior.dir, copy, { recursive: true });
  assert.doesNotThrow(() => L.verifyRevision(copy));
  const manifest = L.readJson(path.join(copy, 'manifest.json'));
  manifest.views[0].generated.capture_key = 'f'.repeat(64); manifest.revision_id = L.revisionIdentity(manifest); manifest.views[0].generated.revision_id = manifest.revision_id;
  L.atomicJson(path.join(copy, 'manifest.json'), manifest);
  assert.throws(() => L.verifyRevision(copy), /stale capture key/);
  const record = async retained => {
    const imported = L.importDrop({ drop: x.drop, staging: path.join(x.root, 'again') }), fake = fixture.browser();
    await P.prepareRevision(imported.dir); await R.recordRevision(imported.dir, { retained, capture: fake.hooks.capture, profile: fake.profile });
    return fake.captured;
  };
  assert.deepEqual(await record([prior]), [], 'the intact picture is reused');
  const shot = path.join(prior.dir, 'screenshots/a.png'); fs.chmodSync(shot, 0o644); fs.writeFileSync(shot, 'substituted');
  assert.deepEqual(await record([prior]), ['a'], 'a substituted picture is captured again');
});

test('a predecessor without a capture key is never reused from and still verifies', async t => {
  const x = lab(t), legacy = await fixture.revision(path.join(x.root, 'legacy'));
  L.publishRevision({ dir: legacy.dir, library: x.library }); fixture.drop(x.drop);
  const result = await x.publish();
  assert.deepEqual(result.counts, { captured: 1, reused: 0 }); assert.notEqual(result.revision_id, legacy.manifest.revision_id);
  assert.doesNotThrow(() => x.revision(legacy.manifest.revision_id)); assert.equal(x.revision(legacy.manifest.revision_id).manifest.design_changes, undefined);
  assert.deepEqual((await x.publish('--keep', 'all')).reused, true);
});

test('the compile cache never changes prepared bytes and the script policy still applies on every use', async t => {
  const root = scratch(t), source = path.join(root, 'source'); fs.mkdirSync(source);
  const asset = path.join(root, 'library.js'), net = 'window.net=fetch("https://example.invalid/x")';
  fs.writeFileSync(asset, net); fs.writeFileSync(path.join(source, 'app.js'), 'window.app=1'); fs.writeFileSync(path.join(source, 'local.js'), net);
  fs.writeFileSync(path.join(source, 'index.html'), '<script src="https://example.invalid/library.js"></script><script src="app.js"></script><script type="text/babel">window.inline=<b>x</b></script>');
  fs.writeFileSync(path.join(source, 'untrusted.html'), '<script src="local.js"></script>');
  const profile = { assets: { 'https://example.invalid/library.js': { path: asset, sha256: L.sha256(fs.readFileSync(asset)), version: '1', license: 'MIT', content_type: 'application/javascript', trusted_script: true } }, adapters: [{ path: 'app.js', sha256: L.sha256('window.app=1'), replacement: 'window.adapted=1', reason: 'fixture', review_ref: 'review:fixture', mocked: false }] };
  const plain = await P.prepareDocument({ sourceRoot: source, entry: 'index.html', profile }), cache = new Map();
  const cached = await P.prepareDocument({ sourceRoot: source, entry: 'index.html', profile, compileCache: cache });
  const again = await P.prepareDocument({ sourceRoot: source, entry: 'index.html', profile, compileCache: cache });
  assert.equal(cached.html, plain.html); assert.equal(again.html, plain.html); assert.match(plain.html, /adapted=1/); assert.equal(cache.size, 3);
  // The cached trusted bundle's text is also an untrusted local file: still refused.
  await assert.rejects(P.prepareDocument({ sourceRoot: source, entry: 'untrusted.html', compileCache: cache }), /unsupported network/);
});

test('export, reindex and publish with dependencies reproduce an unedited project', async t => {
  const x = lab(t), asset = path.join(x.root, 'library.js'), url = 'https://example.invalid/library.js';
  fs.writeFileSync(asset, 'window.fixture=1');
  const dependencies = path.join(x.root, 'dependencies.json');
  L.atomicJson(dependencies, { assets: { [url]: { path: asset, sha256: L.sha256('window.fixture=1'), version: '1', license: 'MIT', content_type: 'application/javascript' } }, adapters: [{ path: 'app.js', sha256: L.sha256('window.app=1'), replacement: 'window.adapted=1', reason: 'fixture', review_ref: 'review:fixture', mocked: true }] });
  fixture.pages(x.drop, { views: { a: `<script src="${url}"></script><script src="app.js"></script>` }, files: { 'app.js': 'window.app=1' } });
  const first = await x.publish('--dependencies', dependencies), selected = x.revision(first.revision_id);
  const out = path.join(x.root, 'exported'), exported = await x.cli('export', '--out', out);
  assert.equal(exported.revision_id, first.revision_id); assert.deepEqual([exported.assets, exported.adapters], [1, 1]);
  assert.deepEqual(L.readJson(path.join(out, 'drop.json')), selected.manifest.provenance);
  assert.deepEqual(L.readJson(path.join(out, 'dependencies.json')), selected.manifest.profile.dependencies);
  assert.deepEqual(L.inventory(path.join(out, 'payload')), L.inventory(path.join(selected.dir, 'source')));
  assert.ok(fs.statSync(path.join(out, 'payload/a.html')).mode & 0o200, 'the editing copy is writable');
  await assert.rejects(x.cli('export', '--out', out), /already exists/);
  assert.deepEqual(await run(['reindex', '--drop', out]), { drop: out, files: 2 });
  const again = await x.publishDrop(out, '--dependencies', path.join(out, 'dependencies.json'));
  assert.deepEqual([again.reused, again.revision_id], [true, first.revision_id], 'the same input_id selects the existing revision');
  fs.rmSync(asset);
  await assert.rejects(x.cli('export', '--out', path.join(x.root, 'second')), /example\.invalid\/library\.js.*missing/);
  assert.equal(fs.existsSync(path.join(x.root, 'second')), false); assert.equal(fs.readdirSync(x.root).some(name => name.startsWith('second.tmp')), false);
  fs.writeFileSync(asset, 'window.fixture=2');
  await assert.rejects(x.cli('export', '--out', path.join(x.root, 'third')), /example\.invalid\/library\.js.*no longer matches/);
});

test('reindex rewrites only the file list from payload', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('A') } });
  const before = L.readJson(path.join(x.drop, 'drop.json'));
  await x.write('a.html', fixture.page('Edited'));
  const after = L.readJson(path.join(x.drop, 'drop.json'));
  assert.deepEqual(after.files, L.inventory(path.join(x.drop, 'payload'))); assert.notEqual(after.files[0].sha256, before.files[0].sha256);
  assert.deepEqual({ ...after, files: null }, { ...before, files: null });
});

test('board dates come from the selected revision and survive pruning, rollback and legacy ancestors', async t => {
  const x = lab(t);
  fixture.pages(x.drop, { views: { a: fixture.page('A'), b: fixture.page('B') }, designs: [{ id: 'one', title: 'One', nodes: [{ type: 'screen', view: 'a' }] }, { id: 'two', title: 'Two', nodes: [{ type: 'screen', view: 'b' }] }] });
  const first = await x.publish(), m1 = x.revision(first.revision_id).manifest;
  assert.deepEqual(Object.keys(m1.design_changes).sort(), ['one', 'two']); assert.equal(m1.design_changes.one.changed_at, m1.imported_at); assert.match(m1.design_changes.one.fingerprint, /^[a-f0-9]{64}$/);
  await x.write('b.html', fixture.page('B2'));
  const second = await x.publish(), m2 = x.revision(second.revision_id).manifest;
  assert.equal(m2.design_changes.one.changed_at, m1.imported_at); assert.equal(m2.design_changes.two.changed_at, m2.imported_at);
  await x.write('b.html', fixture.page('B3'));
  const third = await x.publish(), m3 = x.revision(third.revision_id).manifest;
  assert.deepEqual(x.dates(), { one: m1.imported_at, two: m3.imported_at });
  assert.equal((await x.cli('prune', '--keep', '2', '--apply', 'yes')).applied, true);
  assert.deepEqual(x.revisions().toSorted(), [second.revision_id, third.revision_id].toSorted());
  assert.deepEqual(x.dates(), { one: m1.imported_at, two: m3.imported_at }, 'dates do not move when the first revision is pruned');
  await x.cli('rollback', '--revision', second.revision_id);
  assert.deepEqual(x.dates(), { one: m1.imported_at, two: m2.imported_at }, 'a rollback shows the selected revision’s dates');
});

test('plain finalize writes no dates, a legacy selection yields derived dates, and a publish over it records them', async t => {
  const x = lab(t), early = '2026-01-01T00:00:00.000Z', late = '2026-02-01T00:00:00.000Z';
  const a = await fixture.revision(path.join(x.root, 'a'), { importedAt: early });
  assert.equal(a.manifest.design_changes, undefined);
  L.publishRevision({ dir: a.dir, library: x.library }); await tick();
  const b = await fixture.revision(path.join(x.root, 'b'), { importedAt: late, configure: d => { d.source_revision = 'fixture-v2'; } });
  L.publishRevision({ dir: b.dir, library: x.library });
  assert.deepEqual(Object.values(x.dates()), [early], 'the legacy derivation is unchanged');
  await assert.rejects(x.cli('prune'), /board change dates/);
  fixture.drop(x.drop);
  const n1 = await x.publish(), recorded = x.revision(n1.revision_id).manifest;
  assert.deepEqual(Object.values(recorded.design_changes).map(change => change.changed_at), [early], 'the legacy dates are recorded');
  await x.write('index.html', fixture.HTML.replace('Fixture design', 'Edited design'));
  const n2 = await x.publish();
  assert.deepEqual(n2.pruned.removed, [a.manifest.revision_id]);
  assert.doesNotThrow(() => x.revision(b.manifest.revision_id));
  assert.equal((await x.cli('rollback', '--revision', b.manifest.revision_id)).current, true);
  assert.equal((await x.cli('verify')).revision_id, b.manifest.revision_id);
  assert.deepEqual(Object.values(x.dates()), [late], 'a legacy rollback target derives its date from the ancestors still retained');
});

async function history(x, names) {
  const ids = {};
  // Seed unpruned history through the same refusal that preserves a publish
  // when the question service is unavailable.
  const read = x.fake.hooks.readQuestions;
  x.fake.hooks.readQuestions = () => { throw new Error('offline'); };
  try {
    for (const name of names) {
      await x.write('a.html', fixture.page(name));
      const result = await x.publish();
      assert.ok(result.pruned.refused);
      ids[name] = result.revision_id;
    }
  } finally { x.fake.hooks.readQuestions = read; }
  return ids;
}

test('prune keeps the last N intact selections, and its dry run changes nothing', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('seed') } });
  const ids = await history(x, ['A', 'B', 'C']);
  await x.cli('rollback', '--revision', ids.A); Object.assign(ids, await history(x, ['D']));
  const listing = () => fs.readdirSync(path.join(x.library, 'projects/example/revisions')).sort(), pointers = () => fs.readdirSync(path.join(x.library, 'projects/example/history')).sort();
  const before = [listing(), pointers()], dry = await x.cli('prune');
  assert.deepEqual(dry.keep, [ids.D, ids.A, ids.C]); assert.deepEqual(dry.remove.map(r => r.revision_id), [ids.B]); assert.ok(dry.bytes > 0); assert.equal(dry.applied, false);
  assert.deepEqual([listing(), pointers()], before); assert.equal(fs.existsSync(path.join(x.root, '.design-library-pruned')), false);
  const applied = await x.cli('prune', '--apply', 'yes');
  assert.equal(applied.applied, true); assert.deepEqual(listing(), [ids.A, ids.C, ids.D].sort()); assert.deepEqual(pointers(), before[1], 'history pointers stay');
  assert.deepEqual(fs.readdirSync(path.join(x.root, '.design-library-pruned')), [], 'removed folders are not left in the holding folder');
  await assert.rejects(x.cli('rollback', '--revision', ids.B), /pruned/);
  assert.equal((await x.cli('rollback', '--revision', ids.C)).current, true);
  assert.equal((await x.cli('verify')).verified, true);
  await assert.rejects(x.cli('prune', '--keep', '1'), /at least 2/); await assert.rejects(x.cli('prune', '--apply', 'now'), /only yes/);
});

test('prune skips revisions that do not verify, and leaves drafts and never-selected revisions alone', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('seed') } });
  const ids = await history(x, ['A', 'B', 'C', 'D']);
  const shot = path.join(x.revision(ids.C).dir, 'screenshots/a.png'); const picture = fs.readFileSync(shot); fs.chmodSync(shot, 0o644); fs.writeFileSync(shot, 'damaged');
  const unverified = await x.cli('prune', '--keep', '2');
  assert.deepEqual(unverified.keep, [ids.D, ids.B], 'a revision that does not verify does not count toward N'); assert.deepEqual(unverified.remove.map(r => r.revision_id), [ids.A]);
  fs.writeFileSync(shot, picture);
  const draft = await fixture.revision(path.join(x.root, 'draft'), { complete: false }); L.publishRevision({ dir: draft.dir, library: x.library });
  const extra = await fixture.revision(path.join(x.root, 'extra'), { configure: d => { d.source_revision = 'never-selected'; } });
  fs.cpSync(extra.dir, path.join(x.library, 'projects/example/revisions', extra.manifest.revision_id), { recursive: true });
  const applied = await x.cli('prune', '--keep', '2', '--apply', 'yes');
  assert.deepEqual(applied.remove.map(r => r.revision_id).sort(), [ids.A, ids.B].sort());
  assert.deepEqual(x.revisions().sort(), [ids.C, ids.D, draft.manifest.revision_id, extra.manifest.revision_id].sort());
});

test('prune refuses an unverified selection, a sync conflict and a legacy selection', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('seed') } });
  await history(x, ['A', 'B']);
  const conflict = path.join(x.library, 'projects/example/current.sync-conflict-20261108-123000-ABCDEFG.json');
  fs.writeFileSync(conflict, '{}'); await assert.rejects(x.cli('prune'), /sync conflict/); fs.unlinkSync(conflict);
  const selected = x.reader().selected('example'), shot = path.join(selected.dir, 'screenshots/a.png');
  fs.chmodSync(shot, 0o644); fs.writeFileSync(shot, 'damaged'); await assert.rejects(x.cli('prune'), /not verified/);
});

test('publish prunes by default only after selecting a new revision, and --keep controls it', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('seed') } });
  await assert.rejects(x.publish('--keep', '1'), /at least 2/); assert.equal(fs.existsSync(x.library), false, 'nothing was published');
  const ids = [];
  for (const name of ['A', 'B', 'C']) { await x.write('a.html', fixture.page(name)); ids.push(await x.publish()); }
  assert.deepEqual(ids.map(r => r.pruned), [{ removed: [], bytes: 0 }, { removed: [], bytes: 0 }, { removed: [], bytes: 0 }]);
  await x.write('a.html', fixture.page('D')); const d = await x.publish();
  assert.deepEqual(d.pruned.removed, [ids[0].revision_id]); assert.ok(d.pruned.bytes > 0); assert.equal(x.revisions().length, 3);
  await x.write('a.html', fixture.page('E')); const e = await x.publish('--keep', '2');
  assert.equal(x.revisions().length, 2); assert.equal(e.pruned.removed.length, 2);
  await x.write('a.html', fixture.page('F')); const f = await x.publish('--keep', 'all');
  assert.equal(x.revisions().length, 3); assert.equal(f.pruned.keep_lowered, true);
  await x.write('a.html', fixture.page('G')); const g = await x.publish('--keep', 'all');
  assert.equal(g.pruned.keep_lowered, true); assert.equal(g.pruned.removed.length, 1);
  await x.write('a.html', fixture.page('H')); const h = await x.publish('--keep', '10');
  assert.equal(h.pruned.keep_lowered, true); assert.equal(h.pruned.removed.length, 1);
  const reused = await x.publish();
  assert.equal(reused.reused, true); assert.equal(reused.pruned, undefined); assert.equal(x.revisions().length, 3, 'a reused publish does not prune');
  const draft = path.join(x.root, 'incomplete'); fixture.pages(draft, { id: 'example', views: { a: fixture.page('Incomplete') } });
  const descriptor = L.readJson(path.join(draft, 'drop.json')); descriptor.complete = false; descriptor.missing_paths = ['gone.png']; L.atomicJson(path.join(draft, 'drop.json'), descriptor);
  const incomplete = await x.publishDrop(draft);
  assert.equal(incomplete.incomplete, true); assert.equal(incomplete.pruned, undefined); assert.equal(x.revisions().length, 4);
});

test('plain finalize drops dates inherited from a copied revision', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('A') } });
  const { revision_id } = await x.publish(), copy = path.join(x.root, 'derivative'); fs.cpSync(x.revision(revision_id).dir, copy, { recursive: true });
  const manifest = L.readJson(path.join(copy, 'manifest.json')); assert.ok(manifest.design_changes); delete manifest.revision_id; delete manifest.files; L.atomicJson(path.join(copy, 'manifest.json'), manifest);
  assert.equal(L.finalize(copy).design_changes, undefined);
});

const T = require('../lib/design_thumbnail.cjs');
const thumbnailBytes = (x, id, view) => fs.readFileSync(path.join(x.revision(id).dir, 'thumbnails', view + '.webp'));

test('a publish writes one thumbnail per view within the size rule, outside screenshots, and verify refuses a missing or altered one', async t => {
  const x = lab(t); fixture.pages(x.drop, threeBoards({ a: fixture.page('A'), b: fixture.page('B'), c: fixture.page('C') }));
  x.edit(d => { d.views[1].viewport = { width: 390, height: 844 }; d.views[2].viewport = { width: 1440, height: 900 }; d.designs[0].nodes[1].x = 900; d.designs[0].nodes[2].x = 1400; });
  const result = await x.publish(), record = x.revision(result.revision_id), m = record.manifest;
  assert.deepEqual(result.thumbnails, { made: 3, reused: 0 });
  assert.deepEqual(m.views.map(view => view.thumbnail), [
    { path: 'thumbnails/a.webp', width: 640, height: 480 },
    { path: 'thumbnails/b.webp', width: 390, height: 844 },
    { path: 'thumbnails/c.webp', width: 640, height: 400 },
  ]);
  assert.deepEqual(L.thumbnailSize({ width: 1440, height: 900 }), { width: 640, height: 400 });
  for (const view of m.views) {
    assert.equal(view.screenshots.some(shot => shot.path.startsWith('thumbnails/')), false);
    assert.ok(m.files.some(file => file.path === view.thumbnail.path), 'the thumbnail is in the inventory');
  }
  assert.deepEqual(Object.keys(m.profile.thumbnail).sort(), ['encoder', 'max_width', 'quality', 'thumbnailer_sha256']);
  const copy = (name, change) => {
    const dir = path.join(x.root, name); fs.cpSync(record.dir, dir, { recursive: true });
    for (const file of fs.readdirSync(path.join(dir, 'thumbnails'))) fs.chmodSync(path.join(dir, 'thumbnails', file), 0o644);
    change(dir); return dir;
  };
  assert.throws(() => L.verifyRevision(copy('altered', dir => fs.writeFileSync(path.join(dir, 'thumbnails/a.webp'), 'altered'))), /hash\/size mismatch/);
  assert.throws(() => L.verifyRevision(copy('missing', dir => fs.rmSync(path.join(dir, 'thumbnails/b.webp')))), /ENOENT|thumbnail/);
  const resized = copy('resized', dir => {
    const manifest = L.readJson(path.join(dir, 'manifest.json'));
    manifest.views[0].thumbnail.width = 800; manifest.revision_id = L.revisionIdentity(manifest);
    for (const view of manifest.views) view.generated.revision_id = manifest.revision_id;
    L.atomicJson(path.join(dir, 'manifest.json'), manifest);
  });
  assert.throws(() => L.verifyRevision(resized), /thumbnail outside the size rule/);
  const dropped = copy('dropped', dir => {
    const manifest = L.readJson(path.join(dir, 'manifest.json'));
    delete manifest.views[0].thumbnail; manifest.revision_id = L.revisionIdentity(manifest);
    for (const view of manifest.views) view.generated.revision_id = manifest.revision_id;
    L.atomicJson(path.join(dir, 'manifest.json'), manifest);
  });
  assert.throws(() => L.verifyRevision(dropped), /thumbnail required/);
});

test('reused views keep their thumbnail, an older revision without thumbnails gets them made the same way, and board dates do not move', async t => {
  const x = lab(t); fixture.pages(x.drop, threeBoards({ a: fixture.page('A'), b: fixture.page('B') }));
  const plain = { ...x.fake.hooks, thumbnailProfile: () => null };
  const legacy = await run(['publish', '--drop', x.drop, '--staging', path.join(x.root, 'staging'), '--library', x.library], plain);
  const old = x.revision(legacy.revision_id).manifest;
  assert.equal(old.views.some(view => view.thumbnail), false, 'a revision written before thumbnails');
  assert.equal(old.profile.thumbnail, undefined);
  assert.doesNotThrow(() => L.verifyRevision(x.revision(legacy.revision_id).dir));
  await tick();
  const added = await x.publish();
  assert.notEqual(added.revision_id, legacy.revision_id, 'adding thumbnails makes a new revision');
  assert.deepEqual(added.counts, { captured: 0, reused: 2 }, 'no view is captured again');
  assert.deepEqual(added.thumbnails, { made: 2, reused: 0 });
  const m = x.revision(added.revision_id).manifest;
  assert.deepEqual(Object.fromEntries(Object.entries(m.design_changes).map(([id, c]) => [id, c.changed_at])), Object.fromEntries(Object.entries(old.design_changes).map(([id, c]) => [id, c.changed_at])), 'no board change date moved');
  x.edit(d => { d.views[0].title = 'Renamed'; });
  const renamed = await x.publish();
  assert.deepEqual(renamed.thumbnails, { made: 0, reused: 2 });
  for (const view of ['a', 'b']) assert.deepEqual(thumbnailBytes(x, renamed.revision_id, view), thumbnailBytes(x, added.revision_id, view));
  // The same picture under the same settings gives the same bytes when made again.
  const again = path.join(x.root, 'again.webp'), shot = fs.readFileSync(path.join(x.revision(added.revision_id).dir, 'screenshots/a.png'));
  await x.fake.hooks.thumbnail({ png: shot, width: 640, height: 480, settings: m.profile.thumbnail, file: again });
  assert.deepEqual(fs.readFileSync(again), thumbnailBytes(x, added.revision_id, 'a'));
});

test('a changed encoder quality remakes thumbnails and recaptures nothing', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('A'), b: fixture.page('B') } });
  const first = await x.publish();
  const lower = { ...x.fake.hooks, thumbnailProfile: () => ({ ...T.thumbnailProfile(), quality: 0.5 }) };
  const second = await run(['publish', '--drop', x.drop, '--staging', path.join(x.root, 'staging'), '--library', x.library], lower);
  assert.notEqual(second.revision_id, first.revision_id);
  assert.deepEqual(second.counts, { captured: 0, reused: 2 });
  assert.deepEqual(second.thumbnails, { made: 2, reused: 0 });
  assert.notDeepEqual(thumbnailBytes(x, second.revision_id, 'a'), thumbnailBytes(x, first.revision_id, 'a'));
});

test('a revision written before thumbnails verifies unchanged', async t => {
  const root = scratch(t), legacy = await fixture.revision(root);
  assert.equal(legacy.manifest.views[0].thumbnail, undefined);
  assert.equal(L.verifyRevision(legacy.dir).revision_id, legacy.manifest.revision_id);
});

test('the real encoder makes a WebP of the rule size from a PNG, and the same input gives the same bytes', { skip: !process.env.PENTACLE_TEST_REAL_CHROME }, async t => {
  const root = scratch(t), { chromium } = require('playwright');
  delete process.env.PENTACLE_CHROME;
  const browser = await chromium.launch(R.launchOptions()); t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  await page.setContent('<body style="margin:0;background:linear-gradient(90deg,#123,#9cf)"><h1 style="font:48px sans-serif;color:white">Thumbnail</h1></body>');
  const png = await page.screenshot();
  const settings = T.thumbnailProfile(), size = L.thumbnailSize({ width: 1440, height: 900 }), files = ['one.webp', 'two.webp'].map(name => path.join(root, name));
  for (const file of files) await T.makeThumbnail({ launch: async () => browser, png, ...size, settings, file });
  const [one, two] = files.map(file => fs.readFileSync(file));
  assert.equal(one.subarray(0, 4).toString(), 'RIFF'); assert.equal(one.subarray(8, 12).toString(), 'WEBP');
  assert.deepEqual(one, two);
  assert.deepEqual(T.webpSize(one), size);
  assert.ok(one.length < 30 * 1024, `thumbnail is ${one.length} bytes`);
});

function openReview(revision_id) {
  return { state: 'open', created_at: new Date().toISOString(), envelope: {
    card: { kind: 'review', design: { project_id: 'example', design_id: 'web', revision_id } },
    options: [{ value: 'approve' }],
  } };
}

test('U7 a failed, late, incomplete or malformed prompt list preserves every publish', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('seed') } });
  await history(x, ['A', 'B', 'C']);
  const clock = t.mock.method(performance, 'now', () => 0);
  const recent = { created_at: new Date().toISOString() };
  for (const read of [
    () => { throw new Error('unavailable'); },
    () => Array(2000).fill(recent),
    () => [openReview(undefined)],
    () => { clock.mock.mockImplementation(() => 10001); return []; },
  ]) {
    const before = x.revisions();
    x.fake.hooks.readQuestions = read;
    await x.write('a.html', fixture.page('new-' + before.length));
    const result = await x.publish();
    assert.equal(result.current, true);
    assert.ok(result.pruned.refused);
    assert.deepEqual(x.revisions().sort(), [...before, result.revision_id].sort());
  }
});

test('U8 cap both flags, retain holds above two and only bypass reviews for manual single-project pruning', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('seed') } });
  const ids = await history(x, ['P', 'Q', 'R']);
  const row = openReview(ids.R);
  Object.assign(ids, await history(x, ['S', 'T']));
  for (const count of ['10', 'all']) {
    const preview = await x.cli('prune', '--keep', count);
    assert.equal(preview.keep_lowered, true);
    assert.deepEqual(preview.keep, [ids.T, ids.S, ids.R]);
    assert.equal(preview.remove.length, 2);
  }
  let calls = 0;
  x.fake.hooks.readQuestions = () => { calls++; return [row]; };
  const result = await x.cli('prune', '--keep', '2', '--apply', 'yes');
  assert.deepEqual(result.keep, [ids.T, ids.S, ids.Q, ids.R]);
  assert.deepEqual(x.revisions().sort(), result.keep.sort());
  await assert.rejects(x.publish('--ignore-reviews', 'yes'), /ignore-reviews/);
  await assert.rejects(run(['prune', '--all-projects', '--ignore-reviews', 'yes', '--library', x.library], x.fake.hooks), /ignore-reviews/);
  const bypass = await x.cli('prune', '--keep', '2', '--ignore-reviews', 'yes', '--apply', 'yes');
  assert.deepEqual(bypass.keep, [ids.T, ids.S]);
  assert.deepEqual(x.revisions().sort(), [ids.S, ids.T].sort());
  assert.equal(calls, 1);
});

test('U9 rollback reaches the original until approval releases it and a prune runs', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('seed') } });
  const ids = await history(x, ['Q', 'R']);
  const row = openReview(ids.R);
  x.fake.hooks.readQuestions = () => [row];
  for (const name of ['S', 'T', 'U']) { await x.write('a.html', fixture.page(name)); ids[name] = (await x.publish()).revision_id; }
  for (const name of ['Q', 'S', 'T', 'U']) {
    await tick();
    assert.equal((await x.cli('rollback', '--revision', ids[name])).current, true);
  }
  Object.assign(row, { state: 'consumed', answered_at: new Date().toISOString(), answer: { selections: ['approve'] } });
  await x.cli('prune', '--apply', 'yes');
  await assert.rejects(x.cli('rollback', '--revision', ids.Q), /pruned/);
});

test('U10 one read and one JSON line per project, including refusals before a healthy project', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('seed') } });
  const ids = await history(x, ['A', 'B', 'C', 'D']);
  fs.mkdirSync(path.join(x.library, 'projects/broken'));
  const stub = path.join(x.root, 'agent-orch');
  fs.writeFileSync(stub, `#!/bin/sh
[ "$*" = "prompt list --limit 2000" ] || exit 2
echo call >> "$CALLS"
echo '{"type":"prompt.list.ok","ok":true,"questions":[]}'
`, { mode: 0o755 });
  const calls = path.join(x.root, 'calls');
  const stdout = execFileSync(process.execPath, [require.resolve('../scripts/design-library.cjs'), 'prune', '--all-projects', '--library', x.library, '--apply', 'yes'],
    { encoding: 'utf8', env: { PATH: x.root, CALLS: calls } });
  assert.equal(fs.readFileSync(calls, 'utf8'), 'call\n');
  const lines = stdout.trim().split('\n').map(line => JSON.parse(line));
  assert.deepEqual(lines.map(line => line.project_id), ['broken', 'example']);
  assert.match(lines[0].refused, /not verified/);
  assert.equal(lines[1].applied, true);
  assert.deepEqual(lines[1].remove.map(item => item.revision_id), [ids.A]);
  assert.deepEqual(x.revisions().sort(), [ids.B, ids.C, ids.D].sort());
});

test('publish refuses a screen whose browser content edges disagree without changing selection', async t => {
  const x = lab(t);
  fixture.pages(x.drop, { views: { a: fixture.page('Original') } });
  const first = await x.publish();
  await x.write('a.html', fixture.page('Changed'));
  x.fake.hooks.checkParity = async () => { throw new Error('content edges differ: a'); };
  await assert.rejects(x.publish(), /content edges differ: a/);
  assert.equal(x.reader().selected('example').manifest.revision_id, first.revision_id);
});

test('parity compares screen IDs, prepared pages and viewports to the selected revision', async t => {
  const x = lab(t), checked = [];
  fixture.pages(x.drop, { views: { a: fixture.page('A'), b: fixture.page('B') } });
  x.fake.hooks.checkParity = async screens => { checked.push(screens.map(s => s.id)); };
  const first = await x.publish();
  assert.deepEqual(first.parity, { checked: 2, reused: 0 });
  assert.equal((await x.publish()).revision_id, first.revision_id);
  x.edit(d => { d.views[0].title = 'Renamed'; });
  const second = await x.publish();
  assert.deepEqual(second.parity, { checked: 0, reused: 2 });
  assert.deepEqual(second.counts, { captured: 0, reused: 2 });
  await x.write('a.html', fixture.page('Changed'));
  assert.deepEqual((await x.publish()).parity, { checked: 1, reused: 1 });
  x.edit(d => { d.views[0].id = 'renamed'; });
  assert.deepEqual((await x.publish()).parity, { checked: 1, reused: 1 });
  x.edit(d => { d.views[1].viewport.width = 810; });
  assert.deepEqual((await x.publish()).parity, { checked: 1, reused: 1 });
  assert.deepEqual(checked, [['a', 'b'], ['a'], ['renamed'], ['b']]);
});

test('a new capture profile takes every picture again but compares only changed pages', async t => {
  const x = lab(t), checked = [];
  fixture.pages(x.drop, { views: { a: fixture.page('A'), b: fixture.page('B') } });
  x.fake.hooks.checkParity = async screens => { checked.push(screens.map(s => s.id)); };
  const profile = browser_sha256 => { x.fake.hooks.captureProfile = async () => ({ ...fixture.PROFILE, browser_sha256 }); };
  await x.publish();
  profile('d'.repeat(64));
  const second = await x.publish();
  assert.deepEqual(second.counts, { captured: 2, reused: 0 });
  assert.deepEqual(second.parity, { checked: 0, reused: 2 });
  profile('e'.repeat(64));
  await x.write('a.html', fixture.page('Changed'));
  const third = await x.publish();
  assert.deepEqual(third.counts, { captured: 2, reused: 0 });
  assert.deepEqual(third.parity, { checked: 1, reused: 1 });
  assert.deepEqual(checked, [['a', 'b'], ['a']]);
});

test('parity lists every differing screen of a revision and changes nothing', async t => {
  const x = lab(t);
  fixture.pages(x.drop, { views: { a: fixture.page('A'), b: fixture.page('B'), c: fixture.page('C') } });
  const first = await x.publish();
  await x.write('a.html', fixture.page('Changed'));
  const second = await x.publish();
  const chrome = { a: [['0', 0, 800], ['0.0', 84, 536], ['0.1', 10, 310]], b: [['0', 0, 800], ['0.0', 10, 310]], c: [['0', 0, 800], ['0.0', 0, 300]] };
  const webkit = { a: [['0', 0, 800], ['0.0', 70, 522], ['0.1', 10, 290]], b: [['0', 0, 802], ['0.0', 10, 310]], c: [['0', 0, 800]] };
  x.fake.hooks.parityEngines = { launch: async () => {}, chrome: async ({ id }) => chrome[id], wk: async () => webkit };
  const before = L.inventory(x.library), size = { width: 800, height: 600 };
  const expected = { views: 3, measured: 3, differing: [
    { id: 'a', viewport: size, first: 'a: content edges differ between Chrome and WKWebView at 0.0 (84,536 vs 70,522)', edges: 2, max_px: 20 },
    { id: 'c', viewport: size, first: 'c: content edge correspondence differs between Chrome and WKWebView', edges: 1, max_px: null },
  ], failed: [] };
  assert.deepEqual(await x.cli('parity'), { revision_id: second.revision_id, ...expected });
  assert.deepEqual(await x.cli('parity', '--revision', first.revision_id), { revision_id: first.revision_id, ...expected });
  assert.deepEqual(L.inventory(x.library), before);
  const staged = path.join(x.root, 'staged');
  fs.cpSync(x.revision(second.revision_id).dir, staged, { recursive: true });
  const manifest = L.readJson(path.join(staged, 'manifest.json'));
  delete manifest.revision_id; delete manifest.files;
  L.atomicJson(path.join(staged, 'manifest.json'), manifest);
  assert.deepEqual(await run(['parity', '--dir', staged], x.fake.hooks), { revision_id: null, ...expected });
  assert.deepEqual(L.readJson(path.join(staged, 'manifest.json')), manifest);
  await assert.rejects(run(['parity', '--library', x.library], x.fake.hooks), /--project is required/);
  await assert.rejects(run(['parity', '--library', x.library, '--project', 'unknown'], x.fake.hooks), /has not fully arrived/);
});

test('parity names the screens it could not measure and fails only when an engine cannot run', async t => {
  const x = lab(t), runs = [];
  fixture.pages(x.drop, { views: { a: fixture.page('A'), b: fixture.page('B'), c: fixture.page('C'), d: fixture.page('D'), e: fixture.page('E') } });
  await x.publish();
  const edges = [['0', 0, 800]];
  // The real bridge: one unmeasurable screen ends the whole run without results.
  const bridge = bad => async screens => {
    runs.push(screens.map(s => s.id).join(''));
    const at = screens.find(({ id }) => bad[id]);
    if (at) throw new Error('WKWebView parity check failed: ' + bad[at.id]);
    return Object.fromEntries(screens.map(({ id }) => [id, edges]));
  };
  const chrome = async ({ id }) => { if (id === 'a') throw new Error('a: ready selector not visible'); return edges; };
  x.fake.hooks.parityEngines = { launch: async () => {}, chrome, wk: bridge({ c: 'WKWebView timed out: c', d: 'WKWebView d: Error: hidden' }) };
  const result = await x.cli('parity');
  assert.equal(result.measured, 2); assert.deepEqual(result.differing, []);
  assert.deepEqual(result.failed, [
    { id: 'a', error: 'a: ready selector not visible' },
    { id: 'c', error: 'WKWebView parity check failed: WKWebView timed out: c' },
    { id: 'd', error: 'WKWebView parity check failed: WKWebView d: Error: hidden' },
  ]);
  assert.deepEqual(runs, ['bcde', 'b', 'de', 'e']);
  x.fake.hooks.parityEngines.wk = async () => { throw new Error('spawn /usr/bin/swift ENOENT'); };
  await assert.rejects(x.cli('parity'), /ENOENT/);
  // Without injected engines the lab's missing browser is met first.
  delete x.fake.hooks.parityEngines;
  await assert.rejects(x.cli('parity'), /nonexistent/);
});

test('reselecting an older retained revision checks changed screens before selection', async t => {
  const x = lab(t), oldDrop = path.join(x.root, 'old-drop'), checked = [];
  fixture.pages(x.drop, { views: { a: fixture.page('A'), b: fixture.page('B') } });
  fs.cpSync(x.drop, oldDrop, { recursive: true });
  x.fake.hooks.checkParity = async screens => { checked.push(screens.map(s => s.id)); };
  const old = await x.publish();
  await x.write('a.html', fixture.page('Changed'));
  const current = await x.publish();
  x.fake.hooks.checkParity = async screens => { checked.push(screens.map(s => s.id)); throw new Error('a: content edges differ'); };
  await assert.rejects(x.publishDrop(oldDrop), /content edges differ/);
  assert.equal(x.reader().selected('example').manifest.revision_id, current.revision_id);
  x.fake.hooks.checkParity = async screens => { checked.push(screens.map(s => s.id)); };
  assert.equal((await x.publishDrop(oldDrop)).revision_id, old.revision_id);
  assert.equal(x.reader().selected('example').manifest.revision_id, old.revision_id);
  assert.deepEqual(checked, [['a', 'b'], ['a'], ['a'], ['a']]);
});

const twoScreens = extra => ({ views: { a: fixture.page('A'), b: fixture.page('B'), ...extra } });
const selectedId = x => x.reader().selected('example').manifest.revision_id;

test('a capture failure on a complete drop reports its own reason and keeps the selection', async t => {
  const x = lab(t); fixture.pages(x.drop, twoScreens());
  const first = await x.publish();
  await x.write('a.html', fixture.page('Changed'));
  // A recorded flow on the failed screen must not hide why the screen failed.
  x.edit(d => { d.flows = [{ id: 'tour', title: 'Tour', entry: 'a.html', view_ids: ['a'], viewport: { width: 800, height: 600 }, steps: [{ action: 'assert', name: 'Heading', selector: 'h1' }] }]; });
  x.fake.hooks.capture = async () => { throw new Error('screenshot failed here'); };
  await assert.rejects(x.publish(), /^Error: view a is incomplete: screenshot failed here$/);
  assert.equal(selectedId(x), first.revision_id);
  assert.deepEqual(x.revisions(), [first.revision_id]);
});

test('a capture failure leaves no orphan digest in the recorded draft', async t => {
  const x = lab(t); fixture.pages(x.drop, twoScreens());
  x.edit(d => { d.complete = false; d.missing_paths = ['missing.html']; });
  const capture = x.fake.hooks.capture;
  x.fake.hooks.capture = async options => { if (path.basename(options.file) === 'a.png') throw new Error('screenshot failed here'); return capture(options); };
  const draft = await x.publish();
  assert.equal(draft.current, false);
  const [failed, passed] = x.revision(draft.revision_id).manifest.views;
  assert.deepEqual(failed.compatibility, { status: 'incomplete', reason: 'screenshot failed here', fallback: null });
  assert.equal(failed.prepared, undefined); assert.equal(failed.prepared_content_sha256, undefined);
  assert.match(passed.prepared_content_sha256, /^[a-f0-9]{64}$/);
});

test('a screen that fails preparation cannot become part of the current design', async t => {
  const x = lab(t); fixture.pages(x.drop, twoScreens());
  const first = await x.publish();
  await x.write('b.html', '<img src="missing.png">');
  await assert.rejects(x.publish(), /view b is incomplete: .*missing\.png/);
  assert.equal(selectedId(x), first.revision_id);
  assert.deepEqual(x.revisions(), [first.revision_id]);
});

test('a browser that goes away stops the recording at the first screen', async t => {
  const x = lab(t); fixture.pages(x.drop, twoScreens({ c: fixture.page('C') }));
  let connected = true, attempts = 0;
  t.mock.method(require('playwright').chromium, 'launch', async () => ({ version: () => 'fake-1', isConnected: () => connected, close: async () => {} }));
  x.fake.hooks.capture = async ({ launch }) => { await launch(); attempts++; connected = false; throw new Error('Target page, context or browser has been closed'); };
  const error = await x.publish().then(() => null, caught => caught);
  assert.equal(attempts, 1, 'no later screen was tried');
  assert.equal(error.message, 'a: capture browser stopped: Target page, context or browser has been closed');
  assert.equal(x.reader().catalog().projects.length, 0);
});

// A published revision rewritten and re-identified, then selected, as other code could have left it.
async function alteredRevision(x, alter) {
  const published = x.revision((await x.publish()).revision_id), dir = path.join(x.root, 'altered');
  fs.cpSync(published.dir, dir, { recursive: true });
  const manifest = L.readJson(path.join(dir, 'manifest.json'));
  alter(manifest, dir);
  delete manifest.revision_id; L.atomicJson(path.join(dir, 'manifest.json'), manifest);
  const altered = L.finalize(dir);
  fs.cpSync(dir, path.join(x.library, 'projects/example/revisions', altered.revision_id), { recursive: true });
  L.atomicJson(path.join(x.library, 'projects/example/current.json'), { schema: 'design-current.v1', project_id: 'example', revision_id: altered.revision_id });
  return { altered, dir, good: published.manifest.revision_id };
}
const markIncomplete = view => { view.compatibility = { status: 'incomplete', reason: 'it never loaded', fallback: null }; };
// A complete revision holding a blank screen, as an earlier publisher selected it.
async function blankRevision(x, id) {
  const { altered, dir, good } = await alteredRevision(x, (manifest, dir) => {
    const view = manifest.views.find(v => v.id === id);
    for (const rel of [view.prepared, view.thumbnail.path, ...view.screenshots.map(shot => shot.path)]) fs.rmSync(path.join(dir, rel));
    for (const key of ['prepared', 'prepared_content_sha256', 'generated', 'thumbnail', 'screenshots']) delete view[key];
    markIncomplete(view);
  });
  return { blank: altered, dir, good };
}

test('an older revision with a blank screen stays readable but cannot be selected again', async t => {
  const x = lab(t); fixture.pages(x.drop, twoScreens());
  const { blank, dir, good } = await blankRevision(x, 'b');
  assert.equal(L.verifyRevision(dir).revision_id, blank.revision_id);
  assert.equal(x.reader().selected('example').sync, 'verified');
  assert.equal(selectedId(x), blank.revision_id);
  const refused = /view b is incomplete: it never loaded/;
  // Publishing the same drop finds that revision and must not report it as current.
  fs.rmSync(path.join(x.library, 'projects/example/revisions', good), { recursive: true });
  await assert.rejects(x.publish(), refused);
  assert.throws(() => L.rollback({ library: x.library, project: 'example', revision: blank.revision_id }), refused);
  const other = path.join(x.root, 'other-library');
  assert.throws(() => L.publishRevision({ dir, library: other }), refused);
  assert.equal(fs.existsSync(other), false);
});

function browsers(t) {
  const cache = scratch(t), before = { PENTACLE_CHROME: process.env.PENTACLE_CHROME, PLAYWRIGHT_BROWSERS_PATH: process.env.PLAYWRIGHT_BROWSERS_PATH };
  delete process.env.PENTACLE_CHROME; process.env.PLAYWRIGHT_BROWSERS_PATH = cache;
  t.after(() => { for (const [name, value] of Object.entries(before)) if (value === undefined) delete process.env[name]; else process.env[name] = value; });
  return cache;
}

test('capture uses the named browser and never falls back to system Chrome', t => {
  browsers(t);
  assert.throws(() => R.launchOptions(), /PENTACLE_CHROME/);
  assert.throws(() => R.pinnedBrowser('darwin-arm64'), /is missing at .*npx playwright@1\.63\.0 install chromium/);
  assert.throws(() => R.pinnedBrowser('plan9-mips'), /No pinned capture browser .*PENTACLE_CHROME/);
  process.env.PENTACLE_CHROME = '/named/chrome';
  assert.equal(R.launchOptions().executablePath, '/named/chrome');
});

test('a browser in the cache is used only when its SHA-256 and version match the pin', { skip: process.platform === 'win32' }, t => {
  const cache = browsers(t), { revision, version, builds } = R.PINNED_BROWSER, build = builds['darwin-arm64'];
  const file = path.join(cache, 'chromium-' + revision, ...build.executable), pinned = build.sha256;
  t.after(() => { build.sha256 = pinned; });
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const fake = reported => { fs.writeFileSync(file, `#!/bin/sh\necho "Google Chrome for Testing ${reported}"\n`, { mode: 0o755 }); return L.sha256(fs.readFileSync(file)); };
  fake(version);
  assert.throws(() => R.pinnedBrowser('darwin-arm64'), /SHA-256 does not match/);
  build.sha256 = fake('999.0.0.0');
  assert.throws(() => R.pinnedBrowser('darwin-arm64'), /reports a different version/);
  build.sha256 = fake(version);
  assert.equal(R.pinnedBrowser('darwin-arm64'), file);
});

test('a failed re-capture makes the screen incomplete and leaves the earlier picture alone', async t => {
  const x = lab(t); fixture.pages(x.drop, twoScreens());
  const first = await x.publish(), out = path.join(x.root, 'derived'), before = png(x, first.revision_id, 'a');
  x.fake.hooks.capture = async ({ file }) => { fs.writeFileSync(file, 'half a picture'); throw new Error('page error after the picture'); };
  await assert.rejects(x.cli('record', '--revision', first.revision_id, '--out', out), /view a is incomplete: page error after the picture/);
  const shots = path.join(out, fs.readdirSync(out)[0], 'screenshots');
  assert.deepEqual(fs.readFileSync(path.join(shots, 'a.png')), before);
  assert.deepEqual(fs.readdirSync(shots).sort(), ['a.png', 'b.png']);
});

test('a failed re-capture of a draft lists no picture for the failed screen', async t => {
  const x = lab(t); fixture.pages(x.drop, twoScreens());
  x.edit(d => { d.complete = false; d.missing_paths = ['missing.html']; });
  const draft = await x.publish();
  x.fake.hooks.capture = async () => { throw new Error('page error'); };
  const again = await x.cli('record', '--revision', draft.revision_id, '--out', path.join(x.root, 'derived'));
  const view = L.readJson(path.join(again.dir, 'manifest.json')).views[0];
  assert.equal(view.compatibility.status, 'incomplete');
  assert.equal(view.screenshots, undefined); assert.equal(view.thumbnail, undefined);
});

test('source pictures named by preparation still publish', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: '<img src="missing.png">' }, files: { 'still.png': 'picture' } });
  x.edit(d => { d.views[0].fallback = 'still.png'; d.views.push({ ...d.views[0], id: 'image', entry: 'still.png', fallback: undefined }); });
  const published = await x.publish();
  assert.equal(published.current, true);
  assert.deepEqual(x.revision(published.revision_id).manifest.views.map(v => [v.compatibility.status, v.screenshots[0].path]),
    [['screenshot/video-only', 'source/still.png'], ['screenshot/video-only', 'source/still.png']]);
});

test('a retained incomplete screen is captured and thumbnailed again, not copied', async t => {
  const x = lab(t); fixture.pages(x.drop, twoScreens());
  const { good } = await alteredRevision(x, manifest => markIncomplete(manifest.views[0]));
  fs.rmSync(path.join(x.library, 'projects/example/revisions', good), { recursive: true });
  x.edit(d => { d.views[0].title = 'Renamed'; });
  const next = await x.publish();
  assert.deepEqual(next.counts, { captured: 1, reused: 1 });
  assert.deepEqual(next.thumbnails, { made: 1, reused: 1 });
  assert.equal(next.current, true);
});

test('a browser that cannot start stops at the first screen after one attempt', async t => {
  const x = lab(t); fixture.pages(x.drop, twoScreens({ c: fixture.page('C') }));
  let starts = 0;
  t.mock.method(require('playwright').chromium, 'launch', async () => { starts++; throw new Error('Browser closed during startup'); });
  x.fake.hooks.capture = async ({ launch }) => { await launch(); };
  const error = await x.publish().then(() => null, caught => caught);
  assert.equal(starts, 1, 'no second start');
  assert.equal(error.message, 'a: capture browser did not start: Browser closed during startup');
});

const closedDuringStartup = async () => { throw new Error('Browser closed during startup'); };
const goneBrowser = async () => ({ version: () => 'fake-1', isConnected: () => false, close: async () => {} });
for (const [when, profiled, launched] of [
  ['cannot start before the first screen', false, closedDuringStartup],
  ['cannot start at the first screen', true, closedDuringStartup],
  ['goes away at the first screen', true, goneBrowser],
]) {
  test(`a re-record whose browser ${when} cannot be published`, async t => {
    const x = lab(t); fixture.pages(x.drop, twoScreens());
    const first = await x.publish(), out = path.join(x.root, 'derived'), before = png(x, first.revision_id, 'a');
    t.mock.method(require('playwright').chromium, 'launch', launched);
    if (!profiled) x.fake.hooks.captureProfile = undefined;
    x.fake.hooks.capture = async ({ launch }) => { await launch(); throw new Error('Target closed'); };
    await assert.rejects(x.cli('record', '--revision', first.revision_id, '--out', out), /^Error: a: capture browser (did not start|stopped): /);
    const dir = path.join(out, fs.readdirSync(out)[0]);
    L.finalize(dir);
    assert.throws(() => L.publishRevision({ dir, library: path.join(x.root, 'other') }), /view a is incomplete/);
    assert.deepEqual(fs.readFileSync(path.join(dir, 'screenshots/a.png')), before);
  });
}

test('a prepared page that cannot be written still publishes the named source picture', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: fixture.page('A') }, files: { 'still.png': 'picture' } });
  x.edit(d => { d.views[0].fallback = 'still.png'; });
  const write = fs.writeFileSync;
  t.mock.method(fs, 'writeFileSync', (file, ...rest) => {
    if (String(file).endsWith(path.join('prepared', 'a.html'))) throw new Error('disk full');
    return write(file, ...rest);
  });
  const published = await x.publish();
  assert.equal(published.current, true);
  const [view] = x.revision(published.revision_id).manifest.views;
  assert.deepEqual([view.compatibility.status, view.screenshots[0].path, view.prepared], ['screenshot/video-only', 'source/still.png', undefined]);
});

// A finished revision with one recorded flow, made with the same profile a re-record will use.
async function recordedFlow(root) {
  const made = await fixture.revision(root, { mediaBytes: 10, configure: d => { d.flows[0].steps = [{ action: 'click', name: 'Open', selector: '#session' }, { action: 'assert', name: 'Opened', selector: '#state' }]; } });
  const file = path.join(made.dir, 'manifest.json'), manifest = L.readJson(file), flow = manifest.flows[0];
  fs.renameSync(path.join(made.dir, 'videos/large.mp4'), path.join(made.dir, 'videos/media.mp4'));
  fs.renameSync(path.join(made.dir, 'videos/raw.webm'), path.join(made.dir, 'videos/media.webm'));
  fs.writeFileSync(path.join(made.dir, 'screenshots/media-00.png'), 'earlier flow picture');
  Object.assign(manifest.profile, { capture: fixture.PROFILE, recorder_sha256: L.sha256(fs.readFileSync(require.resolve('../lib/design_record.cjs'))), playwright: require('playwright/package.json').version });
  manifest.input_id = L.inputIdentity(manifest.provenance, manifest.profile);
  Object.assign(flow, { video: 'videos/media.mp4', recording: 'videos/media.webm', screenshots: [{ name: 'Initial state', path: 'screenshots/media-00.png' }], compatibility: { status: 'offline-interactive', reason: 'recorded earlier' }, generated: R.binding(manifest, flow, fixture.PROFILE.browser, flow.viewport) });
  delete manifest.revision_id; L.atomicJson(file, manifest);
  return { dir: made.dir, manifest: L.finalize(made.dir) };
}
// Records flows without a browser. `click` decides whether the flow gets past its first step.
function flowBrowser(t, click = async () => {}) {
  const chrome = process.env.PENTACLE_CHROME;
  process.env.PENTACLE_CHROME = 'no-browser-is-launched';
  t.after(() => { if (chrome === undefined) delete process.env.PENTACLE_CHROME; else process.env.PENTACLE_CHROME = chrome; });
  let shots = 0, videos;
  const locator = { first: () => locator, waitFor: async () => {}, evaluate: async () => {}, click };
  const video = () => ({ path: async () => { const file = path.join(videos, 'raw.webm'); fs.writeFileSync(file, 'new webm'); return file; } });
  const page = { on() {}, setContent: async () => {}, locator: () => ({ evaluate: async () => {} }), frameLocator: () => ({ locator: () => locator }), screenshot: async ({ path: file }) => fs.writeFileSync(file, 'new picture ' + ++shots), waitForTimeout: async () => {}, video };
  const context = { on() {}, route: async () => {}, newPage: async () => page, close: async () => {} };
  const browser = { version: () => 'fake-1', isConnected: () => true, close: async () => {}, newContext: async options => { videos = options.recordVideo?.dir; return context; } };
  t.mock.method(require('playwright').chromium, 'launch', async () => browser);
}
function editingCopy(from, dir) {
  fs.cpSync(from, dir, { recursive: true });
  const copy = L.readJson(path.join(dir, 'manifest.json')); delete copy.revision_id; delete copy.files; L.atomicJson(path.join(dir, 'manifest.json'), copy);
  return dir;
}
// Stand-ins for ffmpeg and ffprobe that accept the recording.
function mediaTools(t, root) {
  const tools = { PENTACLE_FFMPEG: 'for last; do :; done\nif [ "$last" = - ]; then printf \'0,aaaa\\n1,bbbb\\n\'; else echo new mp4 > "$last"; fi', PENTACLE_FFPROBE: 'echo \'{"streams":[{"codec_name":"h264","pix_fmt":"yuv420p","width":800,"height":600}],"format":{"duration":"1"}}\'' };
  for (const [name, script] of Object.entries(tools)) {
    const earlier = process.env[name], file = path.join(root, name);
    fs.writeFileSync(file, `#!/bin/sh\n${script}\n`, { mode: 0o755 }); process.env[name] = file;
    t.after(() => { if (earlier === undefined) delete process.env[name]; else process.env[name] = earlier; });
  }
}
const rerecord = dir => R.recordRevision(dir, { profile: fixture.PROFILE, capture: async ({ file }) => fs.writeFileSync(file, fixture.PNG) });

test('a flow that fails to record again keeps no earlier recording and cannot be selected', async t => {
  const root = scratch(t), library = path.join(root, 'library'), earlier = await recordedFlow(path.join(root, 'earlier'));
  L.publishRevision({ dir: earlier.dir, library });
  const dir = editingCopy(earlier.dir, path.join(root, 'derived'));
  flowBrowser(t, async () => { throw new Error('nothing to click'); });
  await assert.rejects(rerecord(dir), /nothing to click/);
  const [flow] = L.readJson(path.join(dir, 'manifest.json')).flows;
  assert.deepEqual(flow.compatibility, { status: 'incomplete', reason: 'nothing to click' });
  for (const key of ['video', 'recording', 'screenshots', 'generated', 'media_info']) assert.equal(flow[key], undefined, key);
  assert.equal(fs.readFileSync(path.join(dir, 'screenshots/media-00.png'), 'utf8'), 'earlier flow picture');
  assert.deepEqual(fs.readdirSync(path.join(dir, 'videos')).sort(), ['media.mp4', 'media.webm']);
  const failed = L.finalize(dir), refused = /flow media is incomplete: nothing to click/;
  assert.throws(() => L.publishRevision({ dir, library }), refused);
  // Held in a library as another writer could leave it: still readable, never selectable.
  fs.cpSync(dir, path.join(library, 'projects/example/revisions', failed.revision_id), { recursive: true });
  assert.equal(L.createLibraryReader(library).revision('example', failed.revision_id).manifest.revision_id, failed.revision_id);
  assert.throws(() => L.rollback({ library, project: 'example', revision: failed.revision_id }), refused);
  assert.equal(L.createLibraryReader(library).selected('example').manifest.revision_id, earlier.manifest.revision_id);
});

test('a recording stopped while its files are moved into place cannot be finalized', async t => {
  const root = scratch(t), earlier = await recordedFlow(path.join(root, 'earlier'));
  const dir = editingCopy(earlier.dir, path.join(root, 'derived')), stopped = path.join(root, 'stopped');
  mediaTools(t, root); flowBrowser(t);
  const rename = fs.renameSync;
  t.mock.method(fs, 'renameSync', (from, to) => {
    // The folder as it is once the new webm is in place and the new mp4 is not.
    if (to === path.join(dir, 'videos/media.mp4')) fs.cpSync(dir, stopped, { recursive: true });
    return rename(from, to);
  });
  await rerecord(dir);
  assert.equal(fs.readFileSync(path.join(stopped, 'videos/media.webm'), 'utf8'), 'new webm');
  assert.equal(fs.readFileSync(path.join(stopped, 'videos/media.mp4'), 'utf8'), fs.readFileSync(path.join(earlier.dir, 'videos/media.mp4'), 'utf8'));
  assert.throws(() => L.finalize(stopped), /recording did not finish; record it again/);
  assert.equal(L.finalize(dir).state, 'verified');
  // Recording the stopped folder again makes it usable.
  await rerecord(stopped);
  assert.equal(L.finalize(stopped).state, 'verified');
});

test('an incomplete flow that still names media is verified like a recorded one', async t => {
  const root = scratch(t), earlier = await recordedFlow(path.join(root, 'earlier'));
  const marked = name => {
    const dir = editingCopy(earlier.dir, path.join(root, name)), file = path.join(dir, 'manifest.json'), manifest = L.readJson(file);
    manifest.flows[0].compatibility = { status: 'incomplete', reason: 'marked by an older writer' };
    return { dir, file, manifest };
  };
  const valid = marked('valid'); L.atomicJson(valid.file, valid.manifest);
  const { revision_id } = L.finalize(valid.dir);
  assert.equal(L.verifyRevision(valid.dir, revision_id).revision_id, revision_id);
  for (const [key, value] of [['video', 'videos/absent.mp4'], ['recording', 'videos/absent.webm']]) {
    const broken = marked(key); broken.manifest.flows[0][key] = value; L.atomicJson(broken.file, broken.manifest);
    assert.throws(() => L.finalize(broken.dir), /flow capture missing/, key);
  }
});

test('reader rollout restores a private recording and still publishes plain pages with the legacy input identity', async t => {
  const x = lab(t);
  const { dir, raw, manifest } = await fixture.compactRevision(path.join(x.root, 'source'), { flow: false });
  const original = L.publishRevision({ dir, library: x.library }).revision_id;
  const seen = [];
  const recorded = await run(['record', '--library', x.library, '--project', 'example', '--revision', original, '--out', path.join(x.root, 'copy')], {
    ...x.fake.hooks, capture: args => { seen.push(L.sha256(args.html)); return x.fake.hooks.capture(args); },
  });
  const copy = L.verifyRevision(recorded.dir);
  assert.deepEqual(seen, [L.sha256(raw)]);
  assert.equal(copy.schema, 'design-library.v1');
  assert.equal(copy.profile.storage, undefined);
  assert.equal(copy.documents, undefined);
  assert.ok(raw.equals(fs.readFileSync(path.join(recorded.dir, copy.views[0].prepared))));
  assert.deepEqual(x.revision(original).manifest, manifest);

  await x.cli('export', '--out', x.drop);
  const plain = await x.publish(), current = x.revision(plain.revision_id).manifest;
  assert.equal(current.schema, 'design-library.v1');
  assert.equal(current.profile.storage, undefined);
  assert.equal(current.documents, undefined);
  const expected = L.toolProfile();
  expected.capture = x.fake.profile;
  expected.thumbnail = require('../lib/design_thumbnail.cjs').thumbnailProfile();
  assert.equal(current.input_id, L.inputIdentity(current.provenance, expected));
  assert.equal(current.files.find(f => f.path === current.views[0].prepared).sha256, L.sha256(raw));
  const again = await x.publish();
  assert.equal(again.reused, true);
  assert.equal(again.revision_id, plain.revision_id);
});

test('plain publish cannot reselect a retained compact revision missing its storage marker', async t => {
  const x = lab(t);
  x.fake.hooks.thumbnailProfile = () => null;
  const plain = await fixture.revision(path.join(x.root, 'plain'));
  const previous = L.publishRevision({ dir: plain.dir, library: x.library }).revision_id;
  const source = path.join(x.root, 'source');
  const { dir, manifest } = await fixture.compactRevision(source, { flow: false });
  const compact = L.publishRevision({ dir, library: x.library }).revision_id;
  L.rollback({ library: x.library, project: 'example', revision: previous });

  // Simulate a retained transfer with a valid inventory and the same
  // source and capture profile as the incoming plain publish.
  delete manifest.profile.storage;
  manifest.profile.capture = x.fake.profile;
  manifest.input_id = L.inputIdentity(manifest.provenance, manifest.profile);
  manifest.revision_id = L.revisionIdentity(manifest);
  L.atomicJson(path.join(dir, 'manifest.json'), manifest);
  fs.cpSync(dir, path.join(x.library, 'projects/example/revisions', manifest.revision_id), { recursive: true });
  const drop = path.join(source, 'drop-example');
  const result = await x.publishDrop(drop);
  const selected = x.reader().selected('example').manifest;
  assert.equal(selected.input_id, manifest.input_id);
  assert.equal(selected.schema, 'design-library.v1');
  assert.notEqual(result.revision_id, manifest.revision_id);
  assert.throws(() => x.revision(manifest.revision_id), /storage/);
  assert.equal(x.revision(compact).manifest.schema, 'design-library.v2');
  const repeat = await x.publishDrop(drop);
  assert.equal(repeat.reused, true);
  assert.equal(repeat.revision_id, result.revision_id);
});

const compactStorage = ['--storage', 'shared-data.v1'];

test('compact publish stores one copy of each shared font and image across offline pages', async t => {
  const x = lab(t);
  const font = 'A'.repeat(32768), image = 'B'.repeat(8192), unique = 'C'.repeat(8192);
  const shared = '<style>@font-face{font-family:Example;src:url(data:font/ttf;base64,' + font + ')}</style>' +
    '<img src="data:image/png;base64,' + image + '">';
  fixture.pages(x.drop, threeBoards({
    a: fixture.page('Café ' + shared + shared),
    b: fixture.page('東京 ' + shared + '<img src="data:image/png;base64,' + unique + '">'),
    c: fixture.page('Plain'),
  }));
  const { dir, manifest } = x.revision((await x.publish(...compactStorage)).revision_id);
  const stored = manifest.files.filter(f => f.path.startsWith('prepared/'));
  const bytes = stored.map(f => fs.readFileSync(path.join(dir, f.path), 'latin1'));
  for (const payload of [font, image, unique]) {
    assert.equal(bytes.reduce((n, text) => n + text.split(payload).length - 1, 0), 1, 'one prepared copy');
  }
  assert.ok(stored.reduce((n, f) => n + f.size, fs.statSync(path.join(dir, 'manifest.json')).size) < 3 * (font.length + image.length));
});

test('first compact publish changes only storage, then reuses by format and restores a plain recording', async t => {
  const x = lab(t);
  const image = '<img src="data:image/png;base64,' + 'F'.repeat(8192) + '">';
  fixture.pages(x.drop, threeBoards({ a: fixture.page('Café ' + image), b: fixture.page('東京 ' + image), c: fixture.page('Plain') }));
  const source = L.inventory(x.drop);
  const plain = x.revision((await x.publish()).revision_id), dates = x.dates();
  const result = await x.publish(...compactStorage);
  assert.deepEqual(result.counts, { captured: 0, reused: 3 });
  assert.deepEqual(result.thumbnails, { made: 0, reused: 3 });
  assert.deepEqual(x.fake.captured, ['a', 'b', 'c']);
  assert.deepEqual(x.dates(), dates);
  const { dir, manifest: m } = x.revision(result.revision_id);
  assert.equal(m.schema, 'design-library.v2');
  assert.deepEqual(m.profile, { ...plain.manifest.profile, storage: 'shared-data.v1' });
  assert.notEqual(m.input_id, plain.manifest.input_id);
  assert.deepEqual(m.design_changes, plain.manifest.design_changes);
  assert.deepEqual(Object.keys(m.documents), ['prepared/a.html', 'prepared/b.html']);
  const media = manifest => manifest.files.filter(f => !f.path.startsWith('prepared/'));
  assert.deepEqual(media(m), media(plain.manifest));
  const originals = plain.manifest.views.map(v => fs.readFileSync(path.join(plain.dir, v.prepared)));
  const documents = require('../lib/design_documents.cjs');
  for (const [i, view] of m.views.entries()) {
    const full = L.sha256(originals[i]);
    assert.equal(documents.digests(m).get(view.prepared), full);
    assert.notEqual(view.prepared_content_sha256, full);
    assert.equal(view.prepared_content_sha256, plain.manifest.views[i].prepared_content_sha256);
    assert.equal(view.generated.capture_key, plain.manifest.views[i].generated.capture_key);
    assert.equal(view.generated.reused_from, plain.manifest.revision_id);
    assert.deepEqual(documents.readDocument(m, view.prepared, file => fs.readFileSync(path.join(dir, file))), originals[i]);
  }
  const again = await x.publish(...compactStorage);
  assert.equal(again.reused, true);
  assert.equal(again.revision_id, m.revision_id);

  const seen = [];
  const { capture } = x.fake.hooks;
  x.fake.hooks.capture = args => { seen.push(Buffer.from(args.html)); return capture(args); };
  const copy = await x.cli('record', '--revision', m.revision_id, '--out', path.join(x.root, 'recording'));
  assert.deepEqual(seen, originals);
  const derivative = L.verifyRevision(copy.dir, copy.revision_id);
  assert.equal(derivative.schema, 'design-library.v1');
  assert.equal(derivative.profile.storage, undefined);
  assert.equal(derivative.input_id, plain.manifest.input_id);
  assert.equal(fs.existsSync(path.join(copy.dir, 'prepared/shared')), false);
  const out = path.join(x.root, 'export');
  const exported = await x.cli('export', '--out', out);
  assert.equal(exported.revision_id, m.revision_id);
  assert.deepEqual(L.inventory(path.join(out, 'payload')), m.provenance.files);
  assert.deepEqual(L.inventory(x.drop), source);
  assert.deepEqual(x.revision(m.revision_id).manifest, m);
  const reverted = await x.publish();
  assert.equal(reverted.reused, true);
  assert.equal(reverted.revision_id, plain.manifest.revision_id);
  assert.equal(x.reader().selected('example').manifest.revision_id, reverted.revision_id);
  assert.equal((await x.publish(...compactStorage)).revision_id, m.revision_id);
});

test('compact storage leaves small and unique data inline, even when another project contains the same bytes', async t => {
  const x = lab(t), other = path.join(x.root, 'other');
  const small = '<img src="data:image/gif;base64,' + 'A'.repeat(4092) + '">';
  const unique = '<img src="data:image/png;base64,' + 'B'.repeat(4096) + '">';
  const views = { a: fixture.page(small + unique), b: fixture.page(small) };
  fixture.pages(x.drop, { views });
  fixture.pages(other, { id: 'other', views });
  await assert.rejects(x.publish('--storage', 'unknown'), /storage/);
  await x.publishDrop(other, ...compactStorage);
  const first = await x.publish(...compactStorage);
  const { dir, manifest } = x.revision(first.revision_id);
  assert.equal(manifest.schema, 'design-library.v1');
  assert.equal(manifest.documents, undefined);
  assert.equal(manifest.profile.storage, 'shared-data.v1');
  assert.equal(manifest.files.some(f => f.path.endsWith('.b64')), false);
  const html = fs.readFileSync(path.join(dir, manifest.views[0].prepared), 'utf8');
  assert.ok(html.includes(small) && html.includes(unique));
  assert.deepEqual(first.counts, { captured: 2, reused: 0 });
  const again = await x.publish(...compactStorage);
  assert.equal(again.reused, true);
  assert.equal(again.revision_id, first.revision_id);
  assert.notEqual((await x.publish()).revision_id, first.revision_id);
});

test('a storage marker on a plain revision cannot bypass factoring repeated payloads', async t => {
  const x = lab(t);
  const image = '<img src="data:image/png;base64,' + 'Q'.repeat(4096) + '">';
  fixture.pages(x.drop, { views: { a: fixture.page(image + image) } });
  const { dir, manifest } = x.revision((await x.publish()).revision_id);
  // Simulate a writer that set the input profile but skipped compaction.
  manifest.profile.storage = 'shared-data.v1';
  manifest.input_id = L.inputIdentity(manifest.provenance, manifest.profile);
  const generated = manifest.views[0].generated;
  generated.input_id = manifest.input_id;
  generated.preparation_hash = L.sha256(L.canonical(L.profileIdentity(manifest.profile)));
  generated.revision_id = manifest.revision_id = L.revisionIdentity(manifest);
  const marked = path.join(x.root, 'marked');
  fs.cpSync(dir, marked, { recursive: true });
  L.atomicJson(path.join(marked, 'manifest.json'), manifest);
  L.publishRevision({ dir: marked, library: x.library });
  const result = await x.publish(...compactStorage);
  const current = x.revision(result.revision_id).manifest;
  assert.equal(current.input_id, manifest.input_id);
  assert.equal(current.schema, 'design-library.v2');
  assert.equal(current.documents['prepared/a.html'].parts.length, 2);
  assert.deepEqual(result.counts, { captured: 0, reused: 1 });
});

test('partial sync recovers automatically in both directions and manual rollback requires an intact plain target', async t => {
  const x = lab(t);
  fixture.pages(x.drop, { views: { a: fixture.page('Plain') } });
  const plain = x.revision((await x.publish()).revision_id);
  const image = '<img src="data:image/png;base64,' + 'Z'.repeat(8192) + '">';
  await x.write('a.html', fixture.page('Compact ' + image + image));
  const compact = x.revision((await x.publish(...compactStorage)).revision_id);
  const component = compact.manifest.files.find(f => f.path.endsWith('.b64'));
  const shared = path.join(compact.dir, component.path), page = path.join(plain.dir, plain.manifest.views[0].prepared);
  const pending = path.join(x.root, 'in-flight');
  const { createLiveLibrary } = require('../lib/design_live_library.cjs');
  const live = createLiveLibrary(x.library, { watchFiles: false, pollMs: 60000 });
  t.after(() => live.close());
  async function expectSelection(record, sync) {
    await live.poll();
    await live.sweep();
    await live.idle();
    const project = JSON.parse((await live.listing()).body).projects[0];
    assert.equal(project.sync, sync);
    assert.equal(project.revision_id, record.manifest.revision_id);
  }
  await live.ready;
  await expectSelection(compact, 'verified');
  fs.renameSync(shared, pending);
  await expectSelection(plain, 'pending');
  assert.equal(live.record('example', compact.manifest.revision_id), null);
  fs.renameSync(pending, shared);
  await expectSelection(compact, 'verified');
  const rollback = () => x.cli('rollback', '--revision', plain.manifest.revision_id);
  fs.renameSync(page, pending);
  await assert.rejects(rollback(), /ENOENT/);
  assert.equal(x.reader().selected('example').manifest.revision_id, compact.manifest.revision_id);
  fs.renameSync(pending, page);
  await rollback();
  await expectSelection(plain, 'verified');
  fs.renameSync(page, pending);
  await expectSelection(compact, 'pending');
  fs.renameSync(pending, page);
  await expectSelection(plain, 'verified');
  assert.ok(live.record('example', compact.manifest.revision_id));
});

// What a revision holding a blank screen or a failed flow is refused with, once
// it is the only retained match and selected, as an earlier publisher left it.
async function incompleteRefusals(t, storage, alter) {
  const x = lab(t);
  const image = '<img src="data:image/png;base64,' + 'R'.repeat(8192) + '">';
  fixture.pages(x.drop, threeBoards({ a: fixture.page('A ' + image), b: fixture.page('B'), c: fixture.page('C ' + image) }));
  const published = x.revision((await x.publish(...storage)).revision_id), dir = path.join(x.root, 'altered');
  fs.cpSync(published.dir, dir, { recursive: true });
  const manifest = L.readJson(path.join(dir, 'manifest.json'));
  alter(manifest, dir);
  delete manifest.revision_id; L.atomicJson(path.join(dir, 'manifest.json'), manifest);
  const altered = L.finalize(dir), revisions = path.join(x.library, 'projects/example/revisions');
  assert.equal(altered.schema, storage.length ? 'design-library.v2' : 'design-library.v1');
  fs.cpSync(dir, path.join(revisions, altered.revision_id), { recursive: true });
  L.atomicJson(path.join(x.library, 'projects/example/current.json'), { schema: 'design-current.v1', project_id: 'example', revision_id: altered.revision_id });
  fs.rmSync(path.join(revisions, published.manifest.revision_id), { recursive: true });
  assert.equal(x.reader().selected('example').sync, 'verified');
  const refused = async action => { try { await action(); } catch (error) { return error.message; } assert.fail('not refused'); };
  const other = path.join(x.root, 'other-library');
  const result = {
    publish: await refused(() => x.publish(...storage)),
    rollback: await refused(() => x.cli('rollback', '--revision', altered.revision_id)),
    install: await refused(() => L.publishRevision({ dir, library: other })),
  };
  assert.equal(fs.existsSync(other), false);
  assert.deepEqual(x.revisions(), [altered.revision_id]);
  return result;
}

test('a compact revision with a blank screen or a failed flow gets the refusals of a plain one', async t => {
  const blank = (manifest, dir) => {
    const view = manifest.views.find(v => v.id === 'b');
    for (const rel of [view.prepared, view.thumbnail.path, ...view.screenshots.map(shot => shot.path)]) fs.rmSync(path.join(dir, rel));
    for (const key of ['prepared', 'prepared_content_sha256', 'generated', 'thumbnail', 'screenshots']) delete view[key];
    view.compatibility = { status: 'incomplete', reason: 'it never loaded', fallback: null };
  };
  const failedFlow = manifest => {
    manifest.flows.push({ id: 'tour', title: 'Tour', entry: 'a.html', view_ids: ['a'], viewport: { width: 800, height: 600 }, steps: [{ action: 'assert', name: 'Heading', selector: 'h1' }], compatibility: { status: 'incomplete', reason: 'it never recorded' } });
  };
  for (const [alter, reason] of [[blank, 'view b is incomplete: it never loaded'], [failedFlow, 'flow tour is incomplete: it never recorded']]) {
    const plain = await incompleteRefusals(t, [], alter), compact = await incompleteRefusals(t, compactStorage, alter);
    assert.deepEqual(plain, { publish: reason, rollback: reason, install: reason });
    assert.deepEqual(compact, plain);
  }
});

test('reselecting a retained compact revision checks the complete changed screen before selection', async t => {
  const x = lab(t), oldDrop = path.join(x.root, 'old-drop'), checked = [];
  const image = '<img src="data:image/png;base64,' + 'P'.repeat(8192) + '">';
  fixture.pages(x.drop, threeBoards({ a: fixture.page('A ' + image), b: fixture.page('B ' + image) }));
  fs.cpSync(x.drop, oldDrop, { recursive: true });
  const old = x.revision((await x.publish(...compactStorage)).revision_id);
  assert.equal(old.manifest.schema, 'design-library.v2');
  const rel = old.manifest.views[0].prepared;
  const full = require('../lib/design_documents.cjs').readDocument(old.manifest, rel, file => fs.readFileSync(path.join(old.dir, file))).toString('utf8');
  assert.ok(full.includes(image) && !fs.readFileSync(path.join(old.dir, rel), 'utf8').includes(image));
  await x.write('a.html', fixture.page('Changed'));
  const current = await x.publish(...compactStorage);
  x.fake.hooks.checkParity = async screens => { checked.push(...screens.map(s => [s.id, s.html])); };
  assert.equal((await x.publishDrop(oldDrop, ...compactStorage)).revision_id, old.manifest.revision_id);
  assert.notEqual(current.revision_id, old.manifest.revision_id);
  assert.deepEqual(checked, [['a', full]]);
});

test('a compact publish whose screen or flow fails is refused like a plain one and keeps the selection', async t => {
  const image = '<img src="data:image/png;base64,' + 'U'.repeat(8192) + '">';
  const refusal = async (storage, fault) => {
    const x = lab(t); fixture.pages(x.drop, twoScreens({ a: fixture.page('A ' + image), b: fixture.page('B ' + image) }));
    const first = await x.publish(...storage);
    await x.write('a.html', fixture.page('Changed ' + image));
    fault(x);
    const error = await x.publish(...storage).then(() => null, caught => caught.message);
    assert.equal(selectedId(x), first.revision_id);
    assert.deepEqual(x.revisions(), [first.revision_id]);
    return error;
  };
  const screen = x => { x.fake.hooks.capture = async () => { throw new Error('screenshot failed here'); }; };
  const flow = x => { x.edit(d => { d.flows = [{ id: 'tour', title: 'Tour', entry: 'b.html', view_ids: ['b'], viewport: { width: 801, height: 600 }, steps: [{ action: 'assert', name: 'Heading', selector: 'h1' }] }]; }); };
  for (const [fault, reason] of [[screen, 'view a is incomplete: screenshot failed here'], [flow, 'tour: H.264 viewport dimensions must be even']]) {
    assert.equal(await refusal([], fault), reason);
    assert.equal(await refusal(compactStorage, fault), reason);
  }
});

test('a compact publish of picture-only views is reused when its empty prepared folder is gone', async t => {
  const x = lab(t); fixture.pages(x.drop, { views: { a: '<img src="missing.png">' }, files: { 'still.png': 'picture' } });
  x.edit(d => { d.views[0].fallback = 'still.png'; });
  const first = x.revision((await x.publish(...compactStorage)).revision_id);
  assert.equal(first.manifest.views[0].prepared, undefined);
  assert.equal(first.manifest.files.some(f => f.path.startsWith('prepared/')), false);
  // Empty folders are not listed, so a copy or a sync can leave this one out.
  fs.rmSync(path.join(first.dir, 'prepared'), { recursive: true, force: true });
  assert.equal(x.reader().revision('example', first.manifest.revision_id).manifest.revision_id, first.manifest.revision_id);
  const again = await x.publish(...compactStorage);
  assert.equal(again.reused, true);
  assert.equal(again.revision_id, first.manifest.revision_id);
  // A listed page without its folder is still refused.
  const { canReuse } = require('../scripts/design-compact.cjs');
  const listed = { ...structuredClone(first.manifest), views: [{ ...first.manifest.views[0], prepared: 'prepared/a.html' }] };
  assert.throws(() => canReuse({ dir: first.dir, manifest: listed }, 'shared-data.v1'), /ENOENT/);
});
