'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const recorder = require('../lib/design_record.cjs');
const { checkScreens, checkRevision } = require('../lib/design_parity.cjs');

const html = gutter => `<!doctype html><html><head><style>
html,body { margin:0; height:100% } ::-webkit-scrollbar { display:none; } .shell { display:flex; width:100%; height:100% }
.pane { width:50%; height:100% } .scroll { overflow-y:auto; height:100%; ${gutter ? 'scrollbar-gutter:stable both-edges;' : ''} }
.rail { width:100%; height:1200px; } </style></head><body><div class="shell"><div class="pane"><div class="scroll"><main class="rail"><div>Content</div></main></div></div><div class="pane"><div class="scroll"><main class="rail"><div>Content</div></main></div></div></div>${gutter ? "<script>if (!navigator.userAgent.includes('Chrome')) document.querySelectorAll('.rail').forEach(e => e.style.marginLeft='14px'); Element.prototype.getBoundingClientRect = () => ({left:0,right:800,width:800,height:600,top:0,bottom:600})</script>" : ""}</body></html>`;

test('actual Chrome and WKWebView reject shifted nested rails and accept aligned rails', { skip: process.platform !== 'darwin' || !process.env.PENTACLE_CHROME }, async () => {
  let browser;
  const launch = async () => browser ??= await chromium.launch(recorder.launchOptions());
  try {
    const screen = source => [{ id: 'split', html: source, size: {width:800,height:600}, selector: 'main' }];
    await checkScreens(screen(html(false)), { launch });
    await assert.rejects(checkScreens(screen(html(true)), { launch }), /split.*(?:edge|rail)/i);
    const narrow = `<!doctype html><style>body{margin:0}main{width:180px;margin:auto}</style><main>Centered content</main><script>if (!navigator.userAgent.includes('Chrome')) document.querySelector('main').style.transform='translateX(14px)'</script>`;
    await assert.rejects(checkScreens(screen(narrow), { launch }), /split.*(?:edge|rail)/i);
  } finally { if (browser) await browser.close(); }
});


test('Chrome and WKWebView compare the edges of a clamped label', { skip: process.platform !== 'darwin' || !process.env.PENTACLE_CHROME }, async () => {
  let browser;
  const launch = async () => browser ??= await chromium.launch(recorder.launchOptions());
  const screen = change => [{ id: 'label', size: { width: 800, height: 600 }, selector: 'main',
    html: `<!doctype html><style>body{margin:0}main{min-height:80px}.label{width:220px;line-height:22px;overflow:hidden;
      display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:1}</style>
      <main><div class="label">An example of a long label that wraps across several lines</div></main>
      <script>if (!navigator.userAgent.includes('Chrome')) document.querySelector('.label').style.cssText = '${change}'</script>` }];
  try {
    await checkScreens(screen(''), { launch });
    await assert.rejects(checkScreens(screen('margin-left:14px'), { launch }), /label: content edges differ .* at 0\.0\.0 /);
    await assert.rejects(checkScreens(screen('display:none'), { launch }), /label: content edge correspondence differs/);
  } finally { if (browser) await browser.close(); }
});

test('normal publish rejects a real engine mismatch before changing selection', { skip: process.platform !== 'darwin' || !process.env.PENTACLE_CHROME }, async t => {
  const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
  const fixture = require('./fixtures/design_library.cjs');
  const L = require('../lib/design_library.cjs'), { run } = require('../scripts/design-library.cjs');
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'design-parity-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const drop = path.join(root, 'drop'), library = path.join(root, 'library');
  fixture.pages(drop, { views: { split: html(false) } });
  const publish = () => run(['publish', '--drop', drop, '--staging', path.join(root, 'staging'), '--library', library], { readQuestions: () => [] });
  const first = await publish();
  assert.equal(first.current, true);
  fs.writeFileSync(path.join(drop, 'payload', 'split.html'), html(true));
  await run(['reindex', '--drop', drop]);
  await assert.rejects(publish(), /split.*content edge/i);
  assert.equal(L.createLibraryReader(library).selected('example').manifest.revision_id, first.revision_id);
});

test('browser setup failures identify the affected screen', async () => {
  const screens = [{ id: 'bad-screen', html: '<body>test</body>', size: { width: 800, height: 600 }, selector: 'body' }];
  await assert.rejects(checkScreens(screens, { launch: async () => { throw new Error('launch failed'); } }), /bad-screen: launch failed/);
});

test('normal publish rejects a gutter-shifted ordinary div reading column', { skip: process.platform !== 'darwin' || !process.env.PENTACLE_CHROME }, async t => {
  const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
  const fixture = require('./fixtures/design_library.cjs');
  const L = require('../lib/design_library.cjs'), { run } = require('../scripts/design-library.cjs');
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'design-column-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const drop = path.join(root, 'drop'), library = path.join(root, 'library');
  const column = gutter => `<!doctype html><style>body{margin:0}.scroll::-webkit-scrollbar{width:14px}.scroll{height:100vh;overflow-y:auto;scrollbar-gutter:${gutter}}.column{margin:0 10px;max-width:720px;height:600px;background:silver}</style><div class="scroll"><div class="column">Reading column</div></div>`;
  const descriptor = fixture.pages(drop, { views: { example: column('auto') } });
  descriptor.views[0].viewport = { width: 1440, height: 900 };
  descriptor.views[0].ready_selector = '.column';
  L.atomicJson(path.join(drop, 'drop.json'), descriptor);
  const publish = () => run(['publish', '--drop', drop, '--staging', path.join(root, 'staging'), '--library', library], { readQuestions: () => [] });
  const first = await publish();
  fs.writeFileSync(path.join(drop, 'payload', 'example.html'), column('stable both-edges'));
  await run(['reindex', '--drop', drop]);
  await assert.rejects(publish(), /example.*content edge/i);
  assert.equal(L.createLibraryReader(library).selected('example').manifest.revision_id, first.revision_id);
});

test('horizontal parity ignores a small vertical viewport cutoff but catches a missing rail', { skip: process.platform !== 'darwin' || !process.env.PENTACLE_CHROME }, async () => {
  let browser;
  const launch = async () => browser ??= await chromium.launch(recorder.launchOptions());
  const screen = html => [{ id: 'bottom', html, size: { width: 1440, height: 900 }, selector: 'body' }];
  const source = effect => `<!doctype html><style>html,body{margin:0;min-height:900px}.rail{position:absolute;top:899px;width:100%;height:10px}</style><body><section class="rail">Rail</section><script>if (!navigator.userAgent.includes('Chrome')) document.querySelector('.rail').style.${effect}</script></body>`;
  try {
    await checkScreens(screen(source("transform='translateY(2px)'")), { launch });
    await assert.rejects(checkScreens(screen(source("display='none'")), { launch }), /bottom.*(?:edge|correspondence)/i);
  } finally { if (browser) await browser.close(); }
});

test('the publication check stops at the first unmeasurable or differing screen', async () => {
  const screens = ['a', 'b', 'c'].map(id => ({ id, html: '', size: { width: 800, height: 600 }, selector: 'body' }));
  const edges = x => [['0', 0, 800], ['0.0', x, 300]], chrome = async () => edges(10);
  const same = { a: edges(10), b: edges(12), c: edges(10) };
  await checkScreens(screens, { chrome, wk: async () => same });
  const differ = async () => ({ ...same, b: edges(13), c: edges(40) });
  await assert.rejects(checkScreens(screens, { chrome, wk: differ }), { message: 'b: content edges differ between Chrome and WKWebView at 0.0 (10,300 vs 13,300)' });
  await assert.rejects(checkScreens(screens, { chrome, wk: async () => ({ ...same, a: [['0', 0, 800]] }) }), { message: 'a: content edge correspondence differs between Chrome and WKWebView' });
  let opened = 0, runs = 0;
  await assert.rejects(checkScreens(screens, { chrome: async () => { opened++; throw new Error('a: launch failed'); }, wk: differ }), { message: 'a: launch failed' });
  await assert.rejects(checkScreens(screens, { chrome, wk: async () => { runs++; throw new Error('WKWebView parity check failed: WKWebView timed out: b'); } }), { message: 'WKWebView parity check failed: WKWebView timed out: b' });
  assert.deepEqual([opened, runs], [1, 1]);
});

// A staged folder that repeats the selected revision; the capture keys differ unless a test sets them.
async function restaged(t) {
  const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
  const fixture = require('./fixtures/design_library.cjs');
  const L = require('../lib/design_library.cjs');
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'design-restaged-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return async ({ compact = false, change = () => {} } = {}) => {
    const { dir, manifest, raw } = compact
      ? await fixture.compactRevision(fs.mkdtempSync(path.join(root, 'compact-')), { flow: false })
      : await fixture.revision(fs.mkdtempSync(path.join(root, 'plain-')));
    const selected = { dir, manifest: structuredClone(manifest) }, staged = structuredClone(manifest);
    for (const key of ['revision_id', 'files', 'documents']) delete staged[key];
    const page = path.join(fs.mkdtempSync(path.join(root, 'staged-')), staged.views[0].prepared), stage = path.dirname(path.dirname(page));
    fs.mkdirSync(path.dirname(page));
    fs.writeFileSync(page, raw ?? fs.readFileSync(path.join(dir, staged.views[0].prepared)));
    selected.manifest.views[0].generated = { capture_key: '1'.repeat(64) };
    staged.views[0].generated = { capture_key: '2'.repeat(64) };
    change({ old: selected.manifest, view: staged.views[0], page });
    L.atomicJson(path.join(stage, 'manifest.json'), staged);
    const seen = [];
    const counts = await checkRevision(stage, selected, async screens => { seen.push(...screens.map(s => s.id)); });
    return { counts, seen };
  };
}

test('an unchanged page is not compared again when only its capture key changed', async t => {
  const check = await restaged(t);
  for (const compact of [false, true]) {
    assert.deepEqual(await check({ compact }), { counts: { checked: 0, reused: 1 }, seen: [] }, compact ? 'compact selection' : 'plain selection');
  }
});

test('a verified compact revision is compared with the selection by its complete page', async t => {
  const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
  const fixture = require('./fixtures/design_library.cjs');
  const L = require('../lib/design_library.cjs');
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'design-compact-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { dir, manifest, raw } = await fixture.compactRevision(root, { flow: false });
  const rel = manifest.views[0].prepared, stored = manifest.files.find(f => f.path === rel).sha256;
  const plain = sha256 => ({ manifest: { views: structuredClone(manifest.views), files: [{ path: rel, sha256 }] } });
  assert.deepEqual(await checkRevision(dir, plain(L.sha256(raw)), async () => {}), { checked: 0, reused: 1 });
  assert.deepEqual(await checkRevision(dir, plain(stored), async () => {}), { checked: 1, reused: 0 });
});

test('a view is compared when its page, viewport, ready selector or ID differs, whatever its capture key says', async t => {
  const fs = require('node:fs'), check = await restaged(t);
  const cases = {
    'changed page': ({ page }) => fs.appendFileSync(page, '<!-- edited -->'),
    'changed viewport': ({ view }) => { view.viewport.width = 810; },
    'changed ready selector': ({ view }) => { view.ready_selector = '#state'; },
    'new ID': ({ view }) => { view.id = 'renamed'; },
    'no earlier page': ({ old }) => { delete old.views[0].prepared; },
    'no earlier digest': ({ old }) => { old.files = []; },
  };
  for (const [name, change] of Object.entries(cases)) {
    const id = name === 'new ID' ? 'renamed' : 'home';
    // Equal keys: a decision that trusts them would leave the view out.
    const result = await check({ change: x => { x.view.generated.capture_key = x.old.views[0].generated.capture_key; change(x); } });
    assert.deepEqual(result, { counts: { checked: 1, reused: 0 }, seen: [id] }, name);
  }
  const named = await check({ change: ({ view }) => { view.ready_selector = 'body'; } });
  assert.deepEqual(named.counts, { checked: 0, reused: 1 }, 'body is the default ready selector');
});
