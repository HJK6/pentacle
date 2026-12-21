'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const recorder = require('../lib/design_record.cjs');
const { checkScreens } = require('../lib/design_parity.cjs');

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
