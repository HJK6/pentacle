'use strict';

// The shared lanes rules import their siblings without a suffix. Plain node cannot load that for `.ts`; the test runner
// adds a narrow resolve hook (scripts/lib/shared-lanes-resolve.js). These tests keep that dependency explicit: they fail
// if the shared file ever loads without the hook (the hook is then dead weight), and if the hook widens past its job.

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const ROOT = path.resolve(__dirname, '..');
const HOOK = path.join(ROOT, 'scripts', 'lib', 'shared-lanes-resolve.js');
const LANES_MAP = path.join(ROOT, 'pentacle-chat-core', 'src', 'services', 'lanesMap.ts');

const load = (code, hook) => {
  const env = { ...process.env };
  delete env.NODE_OPTIONS;
  const result = spawnSync(process.execPath, [...(hook ? ['--import', HOOK] : []), '-e', code], { cwd: ROOT, env, encoding: 'utf8' });
  return { status: result.status, stderr: result.stderr, stdout: result.stdout };
};
const requireLanesMap = `console.log(typeof require(${JSON.stringify(LANES_MAP)}).innerBox)`;

test('the shared lanes map does not load under plain node without the hook', () => {
  const plain = load(requireLanesMap, false);
  assert.notEqual(plain.status, 0, 'lanesMap.ts loaded without the hook: the hook is no longer needed, remove it');
  assert.match(plain.stderr, /ERR_MODULE_NOT_FOUND[\s\S]*laneProjects/);
});

test('the shared lanes map loads under the hook with its two siblings', () => {
  const hooked = load(requireLanesMap, true);
  assert.equal(hooked.status, 0, hooked.stderr);
  assert.equal(hooked.stdout.trim(), 'function');
});

test('the hook handles only suffixless relative imports of the shared sources and names a miss', () => {
  const { resolveShared, SHARED_SOURCES } = require(HOOK);
  const parent = require('node:url').pathToFileURL(LANES_MAP).href;
  const seen = [];
  const next = (specifier, context) => { seen.push(specifier); return { url: specifier }; };
  resolveShared('./laneProjects', { parentURL: parent }, next);
  assert.match(seen.pop(), /services\/laneProjects\.ts$/);
  resolveShared('./laneProjects.ts', { parentURL: parent }, next);
  assert.equal(seen.pop(), './laneProjects.ts');
  resolveShared('node:path', { parentURL: parent }, next);
  assert.equal(seen.pop(), 'node:path');
  assert.throws(() => resolveShared('./missingSibling', { parentURL: parent }, next), /'\.\/missingSibling' imported from .*lanesMap\.ts/);
  assert.throws(() => resolveShared('./webLaneStatus', { parentURL: parent }, next), /'\.\/webLaneStatus' imported from/);
  const other = require('node:url').pathToFileURL(path.join(ROOT, 'renderer', 'next', 'lanes.js')).href;
  resolveShared('./anything', { parentURL: other }, next);
  assert.equal(seen.pop(), './anything');
  assert.equal(SHARED_SOURCES.size, 4);
});
