'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { JSDOM, VirtualConsole } = require('jsdom');
const { createTerminalLibrary, holdTyping, LOAD_TIMEOUT_MS } = require('../renderer/next/terminal_library');
const { build, OUT } = require('../scripts/build-web');
const { freezeWebDist } = require('../server/web_build_id');
const { main } = require('../server/index');

const NEXT = path.join(OUT, 'next');
const FILES = { script: '/next/terminal-ONE.js', style: '/next/terminal-ONE.css' };
const flush = () => new Promise(resolve => setImmediate(resolve));
const terminalFiles = () => fs.readdirSync(NEXT).filter(name => name.startsWith('terminal-')).sort();

test.before(async () => { await build(); });

function page(t) {
  const { window } = new JSDOM('<head><link rel="stylesheet" href="data:text/css,"></head>', { url: 'https://fixture.invalid/' });
  t.after(() => window.close());
  const failures = [];
  const library = createTerminalLibrary(window, { files: FILES, onFailure: () => failures.push(1) });
  const tags = () => [window.document.querySelector('link[href*=terminal]'), window.document.querySelector('script')];
  const fire = (tag, type) => tag[`on${type}`](new window.Event(type));
  return { window, library, failures, tags, fire };
}

test('two terminals opened at once ask once, and the library style stays before the page styles', async t => {
  const { window, library, tags, fire } = page(t);
  assert.deepEqual(tags(), [null, null], 'nothing loads before a terminal opens');
  const both = Promise.all([library.load(), library.load()]);
  assert.equal(window.document.querySelectorAll('script').length, 1);
  const [style, script] = tags();
  assert.equal(window.document.querySelector('link'), style);
  assert.deepEqual([script.getAttribute('src'), style.getAttribute('href')], [FILES.script, FILES.style]);
  window.PentacleTerminal = { Terminal: class {} };
  fire(script, 'load'); fire(style, 'load');
  assert.deepEqual(await both, [window.PentacleTerminal, window.PentacleTerminal]);
  assert.equal(await library.load(), window.PentacleTerminal);
  assert.equal(window.document.querySelectorAll('script').length, 1, 'later terminals use the loaded one');
});

for (const [name, fail] of [
  ['a script that cannot be loaded', ({ tags, fire }) => fire(tags()[1], 'error')],
  ['a style that cannot be loaded', ({ tags, fire }) => fire(tags()[0], 'error')],
  ['a script that defines nothing', ({ tags, fire }) => tags().forEach(tag => fire(tag, 'load'))],
]) test(`${name} fails that open only`, async t => {
  const context = page(t), { window, library, failures, tags, fire } = context;
  const first = library.load();
  fail(context);
  await assert.rejects(first, { message: 'Unable to open terminal' });
  assert.deepEqual(tags(), [null, null], 'nothing of the failure stays');
  assert.equal(failures.length, 1);
  const second = library.load();
  window.PentacleTerminal = {};
  tags().forEach(tag => fire(tag, 'load'));
  assert.equal(await second, window.PentacleTerminal);
});

test('a load without an answer counts as failed', async t => {
  const { window, library, tags } = page(t);
  let expire;
  window.setTimeout = (fn, ms) => { assert.equal(ms, LOAD_TIMEOUT_MS); expire = fn; return 1; };
  const load = library.load();
  expire();
  await assert.rejects(load, { message: 'Unable to open terminal' });
  assert.deepEqual(tags(), [null, null]);
});

test('the unseen typing field stays inside the terminal and changes nothing that is typed', t => {
  const { window } = page(t), mount = window.document.createElement('div');
  holdTyping(mount);
  const field = mount.querySelector('textarea.terminal-waiting');
  assert.deepEqual(['autocorrect', 'autocapitalize', 'spellcheck'].map(name => field.getAttribute(name)), ['off', 'off', 'false']);
  // Without a stacking context on the mount the field lies over the Assistant and the popovers and takes their clicks.
  const css = fs.readFileSync(path.join(__dirname, '../renderer/next/style.css'), 'utf8');
  assert.match(css.match(/\.card>\.terminal\{([^}]*)\}/)?.[1] ?? '', /(^|;)isolation:isolate(;|$)/);
  assert.match(css.match(/\.terminal-waiting\{([^}]*)\}/)[1], /position:absolute;inset:0;z-index:/);
});

test('the first page carries no terminal code, and the terminal files carry nothing else', () => {
  const read = name => fs.readFileSync(path.join(NEXT, name), 'utf8');
  assert.equal(/@xterm\/|xterm-viewport|xterm\.css/.test(read('index.html') + read('bundle.js')), false);
  const [style, script, ...others] = terminalFiles();
  assert.deepEqual(others, []);
  assert.match(style, /^terminal-[A-Z0-9]{8}\.css$/);
  assert.match(script, /^terminal-[A-Z0-9]{8}\.js$/);
  assert.ok(read('bundle.js').includes(`/next/${script}`) && read('bundle.js').includes(`/next/${style}`));
  // Other changes keep both names only while nothing else is built into these files.
  const inputs = [...read(script).matchAll(/^\s*\/\/ (\S+\.(?:js|ts|cjs|mjs|json))$/gm)].map(match => match[1]);
  assert.ok(inputs.length >= 5);
  assert.deepEqual(inputs.filter(file => !/^node_modules\/@xterm\/|^renderer\/next\/terminal_part\.js$/.test(file)), []);
});

test('other content gets another name, and the same content its old one', async t => {
  t.after(() => build());
  const names = terminalFiles();
  await build({ minify: true });
  const minified = terminalFiles();
  assert.equal(minified.length, 2);
  assert.deepEqual(minified.filter(name => names.includes(name)), []);
  await build();
  assert.deepEqual(terminalFiles(), names);
});

test('an npm build is minified', () => {
  assert.match(require('../package.json').scripts['build:web'], /--minify$/);
});

// The page of one release, still open while the host changes to another.
test('a tab from before a release gets its own terminal files or none', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'terminal-release-'));
  const profile = path.join(dir, 'profile.js'), token = path.join(dir, 'token');
  fs.writeFileSync(profile, "module.exports={appName:'ReleaseFixture',agents:{},hosts:{local:{kind:'local'}}}");
  fs.writeFileSync(token, 'fixture-token');
  let host, window;
  t.after(async () => { window?.close(); await host?.close(); fs.rmSync(dir, { recursive: true, force: true }); });
  const serve = async (frozen, ...args) => {
    const port = String(host?.port ?? 0);
    await host?.close();
    host = await main(['--profile', profile, '--port', port, ...args], frozen);
  };
  const [style, script] = terminalFiles().map(name => 'next/' + name);
  const release = change => {
    const dist = path.join(dir, change.name);
    fs.cpSync(OUT, dist, { recursive: true });
    fs.appendFileSync(path.join(dist, 'next/bundle.js'), `\n// ${change.name}\n`);
    if (change.terminal) {
      fs.rmSync(path.join(dist, script)); fs.rmSync(path.join(dist, style));
      fs.writeFileSync(path.join(dist, 'next/terminal-OTHER.js'), 'var PentacleTerminal = { other: true };');
      fs.writeFileSync(path.join(dist, 'next/terminal-OTHER.css'), '');
    }
    return freezeWebDist(dist);
  };
  const before = freezeWebDist(OUT), same = release({ name: 'same' }), other = release({ name: 'other', terminal: true });
  assert.equal(new Set([before, same, other].map(frozen => frozen.buildId)).size, 3);

  await serve(before);
  ({ window } = new JSDOM('<head></head>', { url: `http://127.0.0.1:${host.port}/`, resources: 'usable',
    runScripts: 'dangerously', virtualConsole: new VirtualConsole() }));
  const library = () => createTerminalLibrary(window, { files: { script: '/' + script, style: '/' + style } });

  const tab = library();
  await serve(other);
  await assert.rejects(tab.load(), { message: 'Unable to open terminal' });
  assert.equal(window.PentacleTerminal, undefined, 'the other version never runs in this page');
  assert.equal((await fetch(`http://127.0.0.1:${host.port}/${script}`)).status, 404);

  // An expired sign-in answers every file with the login page.
  await serve(before, '--token-file', token);
  await assert.rejects(tab.load(), { message: 'Unable to open terminal' });
  window.eval('var PentacleTerminal = { late: true };');
  await assert.rejects(tab.load(), { message: 'Unable to open terminal' }, 'a late script of a failed try does not count');

  await serve(same);
  assert.equal(typeof (await tab.load()).Terminal, 'function', 'the same tab opens its terminal once its files are back');
});
