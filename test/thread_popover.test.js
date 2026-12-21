'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { createThreadPopover } = require('../renderer/next/thread_popover');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture(t) {
  const dom = new JSDOM('<div class="popover threads-popover"></div>');
  const env = dom.window, host = env.document.querySelector('.popover');
  const clipboard = [];
  Object.defineProperty(env.navigator, 'clipboard', {value: {async writeText(text) { clipboard.push(text); }}});
  const calls = [];
  const cc = {
    async threadScopeGet() { return {namespace:'a'.repeat(64),connectionGeneration:'1'}; },
    threadList() { return new Promise(resolve => calls.push(resolve)); },
    async threadShow() { return wire.show; },
    async threadTimeline() { return wire.timeline; },
  };
  const transcriptView = { renderTranscriptTimelineHtml() {
    return '<button class="slot-chat-copy-btn" data-copy-text="exact&#10;reply"><span>Copy</span></button>';
  } };
  const makeHost = createThreadPopover(cc);
  let current;
  async function open() {
    current = makeHost(host, {env,transcriptView,openStore:async () => ({
      close() {}, async transact(work) { return work({get: async () => undefined}); },
    })});
    await flush();
    return current;
  }
  t.after(() => { current?.destroy(); env.close(); });
  return {host, calls, open, clipboard, cc};
}

test('late list completion cannot replace Settings', async t => {
  const {host, calls, open} = fixture(t);
  const first = await open();
  first.destroy();
  host.textContent = 'Settings';
  calls[0](wire.list);
  await flush();
  assert.equal(host.textContent, 'Settings');
});

test('a stale mount cannot destroy a newer thread and its composer', async t => {
  const {host, calls, open} = fixture(t);
  (await open()).destroy();
  await open();
  calls[1](wire.list);
  await flush();
  host.querySelector('[aria-label="Open Existing"]').click();
  await flush();
  const input = host.querySelector('[data-next-message]');
  assert.ok(input);
  calls[0](wire.list);
  await flush();
  assert.equal(host.querySelector('[data-next-message]'), input);
});

test('copy from a nested transcript button uses the exact message', async t => {
  const {host, calls, open, clipboard} = fixture(t);
  await open();
  calls[0](wire.list);
  await flush();
  host.querySelector('[aria-label="Open Existing"]').click();
  await flush();
  host.querySelector('.slot-chat-copy-btn span').click();
  await flush();
  assert.deepEqual(clipboard, ['exact\nreply']);
});

test('closing during initial list does not permit a namespace switch on reopen', async t => {
  const {host, calls, open, cc} = fixture(t);
  (await open()).destroy();
  cc.threadScopeGet = async () => ({namespace: 'b'.repeat(64), connectionGeneration: '2'});
  await open();
  assert.equal(calls.length, 1);
  calls[0](wire.list);
  await flush();
  assert.equal(host.textContent, 'Threads unavailable.');
});

test('home keeps history and routes new conversations to the existing Threads view', t => {
  const { mountThreadHome } = require('../renderer/next/thread_popover');
  const dom = new JSDOM('<main>History</main><footer></footer>');
  t.after(() => dom.window.close());
  const doc = dom.window.document, host = doc.querySelector('footer');
  let opened = 0;
  const control = mountThreadHome(host, () => { opened++; });
  control.focus();
  assert.equal(doc.activeElement.textContent, 'Open Threads');
  host.querySelector('button').click();
  assert.equal(opened, 1);
  control.dispose();
  assert.equal(host.childElementCount, 0);
  assert.equal(doc.querySelector('main').textContent, 'History');
});
