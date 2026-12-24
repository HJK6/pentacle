'use strict';

// F18: the lane updates gate scenario puts the gate daemon's state back even when its setup fails. The seeder is replaced
// by a stand-in that changes the scratch database and then fails (by its exit, or by printing what is not JSON); the
// daemon's stop and start are recorded.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { seedDaemon } = require('./e2e/lib/next_lanes_updates_scenario');

function setup(t, failure) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lanes-gate-setup-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const scratch = path.join(dir, 'scratch');
  fs.mkdirSync(path.join(scratch, 'memory', 'work'), { recursive: true });
  fs.writeFileSync(path.join(scratch, 'sessions.db'), 'the gate daemon\'s own state');
  fs.writeFileSync(path.join(scratch, 'memory', 'work', 'note.md'), 'kept');
  // Called as: <seeder> --scratch <scratch> --db <db> --memory-root <memory>; it writes over the database and the memory root.
  const seeder = path.join(dir, 'seeder.sh');
  fs.writeFileSync(seeder, `#!/bin/sh\necho seeded > "$5"\necho seeded > "$7/work/note.md"\n${failure === 'exit' ? 'exit 1' : 'echo not-json'}\n`, { mode: 0o755 });
  const calls = [];
  const ctx = {
    runtime: { fixtureScratch: scratch }, python: seeder,
    killDaemon: async () => { calls.push('stop'); }, startDaemonSamePort: async () => { calls.push('start'); },
  };
  return { ctx, calls, scratch };
}

for (const failure of ['exit', 'json']) {
  test(`a seeder that fails (${failure === 'exit' ? 'by its exit' : 'with output that is not JSON'}) after changing state leaves the gate as it was`, async t => {
    const { ctx, calls, scratch } = setup(t, failure);
    await assert.rejects(seedDaemon(ctx));
    assert.equal(fs.readFileSync(path.join(scratch, 'sessions.db'), 'utf8'), 'the gate daemon\'s own state', 'the database is put back');
    assert.equal(fs.readFileSync(path.join(scratch, 'memory', 'work', 'note.md'), 'utf8'), 'kept', 'the memory root is put back');
    assert.equal(fs.existsSync(path.join(scratch, 'lane-updates-keep')), false, 'the kept copy is cleared away');
    assert.equal(calls[0], 'stop');
    assert.equal(calls[calls.length - 1], 'start', 'the daemon runs again, on the state put back');
    assert.equal(calls.filter(call => call === 'start').length, 1, 'it is started once, after the state is back');
  });
}
