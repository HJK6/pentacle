'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const repoRoot = path.resolve(__dirname, '..');
const runner = path.join(repoRoot, 'scripts', 'run-tests.js');
const fixture = 'test/fixtures/runner_home_probe.js';

for (const failing of [false, true]) {
  test(`suite child home isolates marker and is cleaned after ${failing ? 'failure' : 'success'}`, () => {
    const parentHome = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-runner-parent-'));
    const parentMarker = path.join(parentHome, '.pentacle', 'desktop-runtime.json');
    const sentinel = Buffer.from('operator-sentinel\n');
    const inheritedRuntime = path.join(parentHome, 'inherited-runtime');
    const inheritedMarker = path.join(inheritedRuntime, 'desktop-runtime.json');
    try {
      fs.mkdirSync(path.dirname(parentMarker));
      fs.writeFileSync(parentMarker, sentinel);
      fs.mkdirSync(inheritedRuntime);
      fs.writeFileSync(inheritedMarker, sentinel);
      const childEnv = {
        ...process.env,
        HOME: parentHome,
        USERPROFILE: parentHome,
        PENTACLE_RUNTIME_DIR: inheritedRuntime,
        PENTACLE_MARKER_PROBE_FAIL: failing ? '1' : '0',
        PENTACLE_RUNNER_FIXTURES: '1',
      };
      // Node marks a test-file process with this private recursion guard.
      // The nested runner is the subject of this test, not a nested test file.
      delete childEnv.NODE_TEST_CONTEXT;
      const run = spawnSync(process.execPath, [runner, fixture], {
        cwd: repoRoot,
        encoding: 'utf8',
        env: childEnv,
      });
      const output = `${run.stdout || ''}\n${run.stderr || ''}`;
      const found = output.match(/MARKER_PROBE_JSON=(\{[^\r\n]+\})/);
      assert.ok(found, `fixture did not report its home:\n${output}`);
      const child = JSON.parse(found[1]);
      assert.equal(run.status === 0, !failing, output);
      assert.notEqual(path.resolve(child.home), path.resolve(parentHome), 'test child must not use the caller home');
      assert.equal(path.resolve(child.HOME), path.resolve(child.home));
      assert.equal(path.resolve(child.USERPROFILE), path.resolve(child.home));
      assert.deepEqual(fs.readFileSync(parentMarker), sentinel, 'caller marker must remain byte-identical');
      assert.deepEqual(fs.readFileSync(inheritedMarker), sentinel, 'inherited runtime marker must remain byte-identical');
      assert.equal(fs.existsSync(child.home), false, 'owned child home must be removed after the test');
    } finally {
      fs.rmSync(parentHome, { recursive: true, force: true });
    }
  });
}

test('runtime fixture manifest pins the synthetic runner probe', () => {
  const crypto = require('node:crypto');
  const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/runtime_paths/MANIFEST.json')));
  assert.deepEqual(manifest.files.map(row => row.path).sort(),
    [fixture]);
  for (const row of manifest.files) {
    assert.equal(row.synthetic, true);
    assert.equal(row.contains_real_traffic, false);
    assert.equal(crypto.createHash('sha256').update(fs.readFileSync(path.resolve(__dirname, '..', row.path))).digest('hex'), row.sha256);
  }
});
