'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const fixture = require('./fixtures/design_library.cjs');
const L = require('../lib/design_library.cjs');
const { run } = require('../scripts/design-library.cjs');
const { checkScreens } = require('../lib/design_parity.cjs');

test('publish catches a late body font override even when the two engines agree on edges',
  { skip: !process.env.PENTACLE_CHROME }, async t => {
    const root = scratch(t);
    const drop = path.join(root, 'drop'), library = path.join(root, 'library');
    const write = extra => fixture.pages(drop, { id: 'pentacle', views: {
      thread: `<!doctype html><html data-theme="dark"><style>body{margin:0;font:15px system-ui;color:#edf1ef}${extra}</style><body><span data-design-role="body">Text</span></body></html>`
    } });
    // Real sandboxed Chromium, with matching WebKit edges for the single body rail.
    const hooks = { ...fixture.browser().hooks, readQuestions: () => [],
      checkParity: (screens, options) => checkScreens(screens, { ...options,
        wk: async () => ({ thread: [['0', 0, 800]] }) }) };
    const publish = () => run(['publish', '--drop', drop, '--staging', path.join(root, 'stage'),
      '--library', library], hooks);
    write('');
    const first = await publish();
    assert.equal(first.current, true);
    write('body{font-family:Arial}');
    await assert.rejects(publish(), /thread.*body.*font.*Arial/i);
    assert.equal(L.createLibraryReader(library).selected('pentacle').manifest.revision_id, first.revision_id);
  });

const { webThemes, projectStyles, stylesheet } = require('../lib/design_styles.cjs');
const { chromium } = require('playwright');
const recorder = require('../lib/design_record.cjs');
const fonts = path.join(__dirname, 'fixtures');
const styles = projectStyles('pentacle-example');

function scratch(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'roles-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

test('the app styles follow source changes and projects have separate definitions', t => {
  const css = ':root,.sw-dark{--display:Rajdhani;--ink:#fff}.sw-light{--ink:#111}.sw-cosmic{--ink:#abc}' +
    ['.card-title', 'body', '.start'].map(selector =>
      selector + '{font:500 18px var(--display);color:var(--ink)}').join('');
  const changed = webThemes(css);
  assert.equal(changed.light.title.size, 18);
  assert.equal(styles.web.light.title.size, 13.5);
  assert.equal(styles.mobile.light.title.font, 'Cinzel_600SemiBold');
  assert.equal(styles.mobile.light.button.color, '#f5f6f3');
  assert.equal(styles.web.cosmic.title.font, 'Rajdhani');
  const root = scratch(t);
  const project = { web: { paper: { title: { font: 'serif', size: 22, color: '#112233' } } } };
  fs.writeFileSync(path.join(root, 'other.json'), JSON.stringify(project));
  assert.deepEqual(projectStyles('other', root), project);
  assert.match(stylesheet(project.web), /font-size:22px/);
  assert.equal(projectStyles('unknown', root), null);
});

test('the synchronous writer cannot select an unchecked Pentacle revision', async t => {
  const root = scratch(t), library = path.join(root, 'library');
  const { dir } = await fixture.revision(root, { id: 'pentacle-example' });
  assert.throws(() => L.publishRevision({ dir, library }), /publishCheckedRevision/);
  assert.equal(fs.existsSync(library), false);
  await assert.rejects(L.publishCheckedRevision({ dir, library }, async () => {
    throw new Error('style mismatch');
  }), /style mismatch/);
  assert.equal(fs.existsSync(library), false);
});

test('the checked writer refuses a change in selection during measurement', async t => {
  const root = scratch(t), library = path.join(root, 'library');
  const { dir } = await fixture.revision(root, { id: 'pentacle' });
  const current = path.join(library, 'projects/pentacle/current.json');
  await assert.rejects(L.publishCheckedRevision({ dir, library }, async () => {
    fs.mkdirSync(path.dirname(current), { recursive: true });
    L.atomicJson(current, { revision_id: 'other' });
  }), /selection changed/);
  assert.equal(L.readJson(current).revision_id, 'other');
});

test('a real browser measures visible text, including nested overrides, across themes',
  { skip: !process.env.PENTACLE_CHROME }, async t => {
    const browser = await chromium.launch(recorder.launchOptions());
    t.after(() => browser.close());
    const wk = async () => ({ sample: [['0', 0, 800]] });
    const check = (page, themes = styles.web, newView = true) => checkScreens([{
      id: 'sample', html: page, size: { width: 800, height: 600 }, selector: 'body', themes, newView
    }], { launch: () => browser, wk });
    const html = (markup, css = '', theme = 'dark', themes = styles.web) =>
      '<!doctype html><html data-theme="' + theme + '"><style>body{margin:0;min-height:1px}' +
      stylesheet(themes) + css + '</style><body>' + markup + '</body></html>';
    const body = '<span data-design-role="body"><span>Sample</span></span>';
    await assert.rejects(check(html('Missing tags')), /sample.*tag visible text/);
    await check(html('Edited legacy text'), styles.web, false);
    await check(html('<span hidden>Hidden text</span>'));
    await assert.rejects(check(html(body, '', 'unknown')), /sample.*data-theme/);
    await assert.rejects(check(html(body.replace('body', 'heading'))), /sample.*heading.*data-design-role/);
    await assert.rejects(check(html(body, 'span span{font-family:Arial}')), /body.*font.*Arial/);
    await assert.rejects(check(html(body, 'span span{font-size:9px}')), /body.*size.*9px/);
    await assert.rejects(check(html(body, 'span span{color:red}')), /body.*color.*255, 0, 0/);
    const parts = '<span data-design-role="title">Title</span>' + body + '<button data-design-role="button">Start</button>';
    const face = (name, src) => '@font-face{font-family:' + name + ';src:url(data:font/woff2;base64,' + src + ')}';
    const sample = fs.readFileSync(path.join(fonts, 'Rajdhani_500Medium.woff2')).toString('base64');
    await assert.rejects(check(html(parts, '', 'cosmic')), /title.*load.*Rajdhani/);
    await assert.rejects(check(html(parts, face('Rajdhani', 'AAAA'), 'cosmic')), /title.*load.*Rajdhani/);
    for (const [surface, themes] of Object.entries(styles)) {
      // A tiny font alias fixture exercises loading and family selection, not glyph fidelity.
      const faces = new Set(Object.values(themes).flatMap(roles => Object.values(roles).map(r => r.font)));
      faces.delete('system-ui');
      const css = [...faces].map(name => face(name, sample)).join('') + (surface === 'mobile' ? 'body{zoom:3}' : '');
      for (const theme of ['dark', 'light', 'cosmic']) await check(html(parts, css, theme, themes), themes);
    }
  });

test('direct publication distinguishes an edited legacy screen from a new untagged screen', async t => {
  const root = scratch(t), library = path.join(root, 'library'), project = 'pentacle-example';
  const build = (id, text) => fixture.revision(root, {
    id: project, html: '<!doctype html><style>body{margin:0}</style><body>' + text + '</body>',
    configure(drop) { drop.views[0].id = id; },
  });
  // Restore a synthetic pre-check board without invoking either publish path.
  const old = await build('home', 'Before');
  const revisions = path.join(library, 'projects', project, 'revisions');
  fs.mkdirSync(revisions, { recursive: true });
  fs.renameSync(old.dir, path.join(revisions, old.manifest.revision_id));
  L.rollback({ library, project, revision: old.manifest.revision_id });
  const seen = [];
  const measure = async (screens, options) => {
    assert.equal(screens.length, 1);
    const [screen] = screens;
    assert.deepEqual(screen.themes, styles.web);
    seen.push([screen.id, screen.newView]);
    if (process.env.PENTACLE_CHROME) {
      await checkScreens(screens, { ...options, wk: async () => ({ [screen.id]: [['0', 0, 800]] }) });
    }
  };
  const edit = await build('home', 'After');
  const legacy = await L.publishCheckedRevision({ dir: edit.dir, library }, measure);
  const added = await build('extra', 'New screen');
  const publish = () => L.publishCheckedRevision({ dir: added.dir, library }, measure);
  if (process.env.PENTACLE_CHROME) {
    await assert.rejects(publish(), /extra.*tag visible text/);
    assert.equal(legacy.current, true);
    assert.deepEqual(legacy.parity.warnings, [unmarked]);
    assert.equal(L.createLibraryReader(library).selected(project).manifest.revision_id, edit.manifest.revision_id);
  } else {
    await publish();
  }
  assert.deepEqual(seen, [['home', false], ['extra', true]]);
});

test('a tagged screen cannot become legacy by dropping its last role', { skip: !process.env.PENTACLE_CHROME }, async t => {
  const root = scratch(t), library = path.join(root, 'library'), id = 'pentacle-example';
  const publish = async markup => {
    const html = '<!doctype html><html data-theme="dark"><style>body{margin:0;font-family:Arial}' +
      stylesheet(styles.web) + '</style><body>' + markup + '</body></html>';
    const { dir } = await fixture.revision(root, { id, html });
    return L.publishCheckedRevision({ dir, library }, (screens, options) => checkScreens(screens, {
      ...options, wk: async () => ({ home: [['0', 0, 800]] }),
    }));
  };
  const first = await publish('<span data-design-role="body">Before</span>');
  assert.equal(first.current, true);
  await assert.rejects(publish('<span>After</span>'), /home.*tag visible text/);
  assert.equal(L.createLibraryReader(library).selected(id).manifest.revision_id, first.revision_id);
});

test('a stable pointer to a missing revision can be replaced by a verified publish', async t => {
  const root = scratch(t), library = path.join(root, 'library');
  const { dir, manifest } = await fixture.revision(root);
  const pointer = path.join(library, 'projects/example/current.json');
  fs.mkdirSync(path.dirname(pointer), { recursive: true });
  L.atomicJson(pointer, { schema: 'design-current.v1', project_id: 'example', revision_id: 'a'.repeat(64) });
  await L.publishCheckedRevision({ dir, library }, async () => {});
  assert.equal(L.createLibraryReader(library).selected('example').manifest.revision_id, manifest.revision_id);
});

const unmarked = { screen: 'home', message: 'Not checked: this screen has no design parts marked' };

test('script-rendered role loss reports an unchecked screen', { skip: !process.env.PENTACLE_CHROME }, async t => {
  const root = scratch(t), library = path.join(root, 'library');
  const publish = async markup => {
    const html = '<!doctype html><html data-theme="dark"><style>body{margin:0}' + stylesheet(styles.web) +
      '</style><body><script>document.body.innerHTML=' + JSON.stringify(markup) + '</script></body></html>';
    const { dir } = await fixture.revision(root, { id: 'pentacle-example', html });
    return L.publishCheckedRevision({ dir, library }, (screens, options) => checkScreens(screens, {
      ...options, wk: async () => ({ home: [['0', 0, 800]] }),
    }));
  };
  const first = await publish('<span data-design-role="body">Before</span>');
  assert.equal(first.current, true);
  assert.equal(first.parity.warnings, undefined);
  const edit = await publish('<span>After</span>');
  assert.equal(edit.current, true);
  assert.deepEqual(edit.parity.warnings, [unmarked]);
});
