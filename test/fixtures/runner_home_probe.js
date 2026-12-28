'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

test('test runner child writes only to its assigned home', () => {
  const home = os.homedir();
  // The suite runner owns the child's runtime directory independently of the Web host.
  const runtime = process.env.PENTACLE_RUNTIME_DIR;
  assert.equal(runtime, path.join(home, '.pentacle'));
  const marker = path.join(runtime, 'desktop-runtime.json');
  fs.mkdirSync(path.dirname(marker), { recursive: true });
  fs.writeFileSync(marker, 'fixture-runtime-marker\n');
  console.log(`MARKER_PROBE_JSON=${JSON.stringify({ home, HOME: process.env.HOME, USERPROFILE: process.env.USERPROFILE })}`);
  assert.equal(fs.readFileSync(marker, 'utf8'), 'fixture-runtime-marker\n');
  if (process.env.PENTACLE_MARKER_PROBE_FAIL === '1') {
    assert.fail('intentional fixture failure after marker write');
  }
});
