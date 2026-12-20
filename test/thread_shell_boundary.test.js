'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createThreadShellBoundary } = require('../renderer/next/thread_shell_boundary');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

test('captured target expires on selection changes, show refresh and disconnect even after switching back', async () => {
  const namespace = 'a'.repeat(64); let invalidations = 0;
  const shell = createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }),
    onInvalidate: () => { invalidations++; } });
  assert.equal(await shell.open(), true); shell.select(wire.show.thread_id); assert.equal(shell.applyShow(wire.show), true);
  const first = shell.capture(); assert.equal(first.isCurrent(wire.append_request), true);
  shell.select('another'); shell.select(wire.show.thread_id); assert.equal(shell.applyShow(wire.show), true);
  assert.equal(first.isCurrent(wire.append_request), false);
  const second = shell.capture(); shell.applyShow(wire.show); assert.equal(second.isCurrent(wire.append_request), false);
  const third = shell.capture(); shell.invalidate(); assert.equal(third.isCurrent(wire.append_request), false);
  assert.ok(invalidations >= 4);
});

test('rotated namespace and a scope response arriving after disconnect remain unavailable', async () => {
  let namespace = 'a'.repeat(64), release;
  const shell = createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }) });
  assert.equal(await shell.open(), true); namespace = 'b'.repeat(64); assert.equal(await shell.open(), false);
  assert.equal(shell.current().verified, false);
  const delayed = createThreadShellBoundary({ readScope: () => new Promise(resolve => { release = resolve; }) });
  const opening = delayed.open(); delayed.invalidate(); release({ namespace: 'a'.repeat(64), connectionGeneration: '1' });
  assert.equal(await opening, false); assert.equal(delayed.current().verified, false);
});
