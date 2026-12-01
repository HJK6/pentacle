'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const { mountCopyAgentIdButton } = require('../renderer/next/copy_agent_id');

function harness({ getStreamId, writeText } = {}) {
  const window = new JSDOM('<main></main>').window;
  const timers = new Map();
  let timerId = 0;
  const control = mountCopyAgentIdButton({
    button(label, html, className) {
      const element = window.document.createElement('button');
      element.type = 'button';
      element.setAttribute('aria-label', label);
      element.title = label;
      element.className = className;
      element.innerHTML = html;
      return element;
    },
    getStreamId,
    writeText,
    setTimeoutFn(fn, delay) { const id = ++timerId; timers.set(id, { fn, delay }); return id; },
    clearTimeoutFn(id) { timers.delete(id); },
  });
  window.document.querySelector('main').append(control.element);
  return { window, control, timers };
}

test('copies the current full stream ID and shows success only after clipboard confirmation', async () => {
  let resolveWrite;
  let current = 'node-b:v2-AbCd1234';
  const writes = [];
  const h = harness({ getStreamId: () => current, writeText: value => {
    writes.push(value);
    return new Promise(resolve => { resolveWrite = resolve; });
  } });
  h.control.setStreamId(current);

  const pending = h.control.copy();
  assert.deepEqual(writes, ['node-b:v2-AbCd1234']);
  assert.equal(h.control.element.classList.contains('is-copied'), false, 'pending is not success');
  assert.equal(h.control.element.getAttribute('aria-busy'), 'true');
  resolveWrite(undefined);
  assert.equal(await pending, true);
  assert.equal(h.control.element.classList.contains('is-copied'), true);
  assert.equal(h.control.element.getAttribute('aria-label'), 'Agent ID copied');
  assert.match(h.control.element.innerHTML, /<path/);
  assert.equal([...h.timers.values()][0].delay, 1200);
});

test('a rejected or refused clipboard write shows retryable failure, then success on retry', async () => {
  let result = Promise.reject(new Error('permission denied'));
  const writes = [];
  const h = harness({ getStreamId: () => 'node-b:v2-B', writeText: value => { writes.push(value); return result; } });
  h.control.setStreamId('node-b:v2-B');

  assert.equal(await h.control.copy(), false);
  assert.equal(h.control.element.classList.contains('is-copy-failed'), true);
  assert.equal(h.control.element.classList.contains('is-copied'), false);
  assert.equal(h.control.element.getAttribute('aria-label'), 'Could not copy agent ID. Try again');
  assert.equal(h.control.element.disabled, false);

  result = Promise.resolve(undefined);
  assert.equal(await h.control.copy(), true);
  assert.deepEqual(writes, ['node-b:v2-B', 'node-b:v2-B']);
  assert.equal(h.control.element.getAttribute('aria-label'), 'Agent ID copied');
});

test('pending writes and success timers from the prior stream cannot update a new selection', async () => {
  let current = 'host:one';
  let resolveWrite;
  let writes = 0;
  const h = harness({ getStreamId: () => current, writeText: () => {
    writes++;
    return new Promise(resolve => { resolveWrite = resolve; });
  } });
  h.control.setStreamId(current);

  const pending = h.control.copy();
  current = 'host:two';
  h.control.setStreamId(current);
  resolveWrite(undefined);
  assert.equal(await pending, false);
  assert.equal(h.control.element.classList.contains('is-copied'), false);
  assert.equal(h.control.element.getAttribute('aria-label'), 'Copy agent ID');

  // A new successful write owns its feedback timer. Changing panes cancels it.
  const nextWrite = h.control.copy();
  resolveWrite(undefined);
  assert.equal(await nextWrite, true);
  const oldTimer = [...h.timers.values()][0]?.fn;
  current = 'host:three';
  h.control.setStreamId(current);
  oldTimer?.();
  assert.equal(h.control.element.getAttribute('aria-label'), 'Copy agent ID');
  assert.equal(h.control.element.classList.contains('is-copied'), false);
  assert.equal(writes, 2);
});

test('an empty or unresolved pane hides the button and never calls the clipboard', async () => {
  let current = '';
  let writes = 0;
  const h = harness({ getStreamId: () => current, writeText: () => { writes++; return Promise.resolve(); } });
  h.control.setStreamId('');
  assert.equal(h.control.element.hidden, true);
  assert.equal(await h.control.copy(), false);
  assert.equal(writes, 0);
});
