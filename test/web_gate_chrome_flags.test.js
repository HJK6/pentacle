'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { headlessChromeArgs } = require('./e2e/lib/chrome_launch.cjs');
const local = require('./e2e/lib/local_chrome.cjs');

// Keep strings (including template literals), remove only executable-source comments.
function stripComments(source) {
  return source.replace(/("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|(\/\*[\s\S]*?\*\/|\/\/[^\n]*)/g,
    (all, literal) => literal || '');
}
const INVENTORY = {
  'question_answer_scroll.cjs': 1, 'thread_review_browser.cjs': 1, 'thread_review_focus.cjs': 1,
  'design_library_probe.cjs': 1,
  'compose_pills_proof.js': 1, 'send_refusal_gate.cjs': 1, 'web_host_recovery_gate.cjs': 1,
  'own_assistant_bootstrap_browser.cjs': 1, 'web_assistant_direct_entry_gate.cjs': 2,
  'web_chat_history_paging_gate.cjs': 1, 'web_chat_history_retention_gate.cjs': 1,
  'web_chat_history_transport_gate.cjs': 1, 'web_default_pane_gate.cjs': 1,
  'web_chat_width_gate.cjs': 1,
  'next_chat_history_window.cjs': 1,
  'web_gate.js': 1, 'web_popouts_gate.cjs': 1, 'web_sidebar_resize_gate.cjs': 1,
  'web_wrap_paste_gate.test.js': 1,
};
function audit(name, source, expected) {
  const code = stripComments(source);
  assert.doesNotMatch(code, /['"]--(?:headless(?:=new)?|use-mock-keychain)['"]/, `${name}: raw policy flags bypass helper`);
  // local_chrome.cjs is the same policy with the local-only network switches added.
  assert.match(code, /require\(['"].*\/(?:chrome_launch|local_chrome)\.cjs['"]\)/, `${name}: helper import missing`);
  assert.equal((code.match(/(?:\.\.\.|args:\s*)headlessChromeArgs\(/g) || []).length, expected, `${name}: executable helper use missing`);
}

test('common Chrome args carry headless and keychain policy; Playwright owns its headless switch', () => {
  const supplied = ['--window-size=1600,900', 'about:blank'];
  const args = headlessChromeArgs(supplied);
  for (const flag of ['--headless=new','--use-mock-keychain','--no-first-run','--no-default-browser-check']) assert.ok(args.includes(flag));
  assert.deepEqual(args.slice(-2), supplied);
  assert.ok(!headlessChromeArgs([], { playwright: true }).some(a => a.startsWith('--headless')));
  assert.ok(headlessChromeArgs([], { playwright: true }).includes('--use-mock-keychain'));
});
test('every declared Chrome launcher uses the executable shared policy', () => {
  const dir = path.join(__dirname, 'e2e');
  for (const [file, count] of Object.entries(INVENTORY)) audit(file, fs.readFileSync(path.join(dir,file),'utf8'), count);
  audit('web_host_identity_browser.cjs', fs.readFileSync(path.join(__dirname,'web_host_identity_browser.cjs'),'utf8'), 1);
  function walk(folder) {
    for (const ent of fs.readdirSync(folder,{withFileTypes:true})) {
      if (['runs','node_modules'].includes(ent.name)) continue;
      const file = path.join(folder,ent.name);
      if (ent.isDirectory()) { walk(file); continue; }
      if (!/\.(js|cjs)$/.test(file) || file.endsWith('chrome_launch.cjs')) continue;
      const code = stripComments(fs.readFileSync(file,'utf8'));
      assert.doesNotMatch(code, /['"]--headless(?:=new)?['"]/, `${file}: unreviewed direct headless flags`);
      if (/chromium\.launch\(|spawn\((?:chrome\(|chrome\b|CHROME\b|chromeBin\b|browserBinary\b)/.test(code)) {
        assert.ok(Object.hasOwn(INVENTORY,path.relative(dir,file)), `${file}: add browser launcher to audited inventory`);
      }
    }
  }
  walk(dir);
});
test('audit mutations reject comment-only flags, missing helper use and old headless syntax', () => {
  const good = "const { headlessChromeArgs } = require('./lib/chrome_launch.cjs'); spawn(chrome, [...headlessChromeArgs()]);";
  audit('fixture',good,1);
  const missing = good.replace('...headlessChromeArgs()', '/* ...headlessChromeArgs(); --use-mock-keychain */');
  assert.notEqual(missing, good, 'mutation applied');
  assert.throws(() => audit('fixture',missing,1), /executable helper use missing/);
  assert.throws(() => audit('fixture',good.replace('...headlessChromeArgs()', "'--headless'"),1), /raw policy flags/);
  assert.throws(() => audit('fixture',good.replace('require(', '/* require(').replace("cjs');", "cjs'); */"),1), /helper import missing/);
});

const RESOLVER = '--host-resolver-rules=';
const LOCAL_ONLY = 'MAP * ^NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost';
const resolverFlags = (args) => args.filter((arg) => arg.startsWith(RESOLVER));

test('the Playwright launch arguments stay exactly as they are', () => {
  assert.deepEqual(headlessChromeArgs([], { playwright: true }), ['--no-first-run', '--no-default-browser-check', '--use-mock-keychain']);
});
test('local Chrome adds no background traffic and one resolver flag that maps every other name to NOTFOUND', () => {
  const args = local.headlessChromeArgs(['--window-size=1600,900']);
  assert.deepEqual(args.slice(0, headlessChromeArgs(['--window-size=1600,900']).length), headlessChromeArgs(['--window-size=1600,900']));
  assert.ok(args.includes('--disable-background-networking'));
  assert.deepEqual(resolverFlags(args), [RESOLVER + LOCAL_ONLY]);
  assert.ok(!args.join(' ').includes('~NOTFOUND'), 'caret, not tilde');
  assert.ok(!args.some((arg) => /NetworkServiceInProcess/.test(arg)));
  assert.deepEqual(local.headlessChromeArgs([], { playwright: true }).slice(0, 3), headlessChromeArgs([], { playwright: true }));
});
test('every resolver rule is folded into one last flag: the callers MAP rules first, the local-only rules last', () => {
  const args = local.headlessChromeArgs(['--no-proxy-server', `${RESOLVER}MAP a.example.test 127.0.0.1, MAP b.example.test 127.0.0.1`,
    'about:blank', `${RESOLVER}MAP rebind.test 127.0.0.1`]);
  assert.deepEqual(resolverFlags(args), [RESOLVER + 'MAP a.example.test 127.0.0.1, MAP b.example.test 127.0.0.1, MAP rebind.test 127.0.0.1, ' + LOCAL_ONLY]);
  assert.equal(args.at(-1), resolverFlags(args)[0], 'the folded flag is the last one');
  assert.ok(args.includes('--no-proxy-server') && args.includes('about:blank'));
});
test('a served host is excluded by its exact name, never by a pattern', () => {
  assert.deepEqual(resolverFlags(local.headlessChromeArgs([], { servedHost: 'served.example.test' })),
    [RESOLVER + LOCAL_ONLY + ', EXCLUDE served.example.test']);
  for (const bad of ['*.example.test', 'served.example.test:8443', 'a.test, EXCLUDE *', '', ' served.example.test', 'served.example.test ']) {
    assert.throws(() => local.headlessChromeArgs([], { servedHost: bad }), /one exact host name/, JSON.stringify(bad));
  }
});
test('the dead system bus address is only in the environment handed to Chrome', () => {
  const before = process.env.DBUS_SYSTEM_BUS_ADDRESS;
  const env = local.localChromeEnv('/nonexistent-run-dir', { HOME: '/made-up-home' });
  assert.deepEqual(env, { HOME: '/made-up-home', DBUS_SYSTEM_BUS_ADDRESS: 'unix:path=/nonexistent-run-dir/no-system-bus' });
  assert.equal(process.env.DBUS_SYSTEM_BUS_ADDRESS, before);
});
test('web_gate.js starts its Chrome through local_chrome.cjs with one resolver source and the dead bus only there', () => {
  const code = stripComments(fs.readFileSync(path.join(__dirname, 'e2e', 'web_gate.js'), 'utf8'));
  assert.match(code, /require\(['"]\.\/lib\/local_chrome\.cjs['"]\)/);
  assert.doesNotMatch(code, /require\(['"]\.\/lib\/chrome_launch\.cjs['"]\)/);
  assert.equal((code.match(/--host-resolver-rules=/g) || []).length, 1, 'only the rebinding rule, passed through the helper');
  assert.equal((code.match(/localChromeEnv\(/g) || []).length, 1);
  assert.match(code, /detached: true, env: localChromeEnv\(scratch\) \}\)/);
  assert.doesNotMatch(code, /NetworkServiceInProcess|withResolverRule/);
  assert.doesNotMatch(stripComments(fs.readFileSync(path.join(__dirname, 'e2e', 'lib', 'local_chrome.cjs'), 'utf8')), /NetworkServiceInProcess/);
});
