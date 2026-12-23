'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { createThreadPopover } = require('../renderer/next/thread_popover');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture(t) {
  const dom = new JSDOM('<div class="popover threads-popover"></div>');
  const env = dom.window, host = env.document.querySelector('.popover');
  installSharedChatView(env);
  const clipboard = [];
  Object.defineProperty(env.navigator, 'clipboard', {value: {async writeText(text) { clipboard.push(text); }}});
  const calls = [];
  const cc = {
    async threadScopeGet() { return {namespace:'a'.repeat(64),connectionGeneration:'1'}; },
    threadList() { return new Promise(resolve => calls.push(resolve)); },
    async threadShow() { return wire.show; },
    async threadTimeline() { return {...wire.timeline,entries:wire.timeline.entries.map((row,index)=>index===0?{...row,text:'exact\nreply',opening_words:'exact reply',full_text:true}:row)}; },
  };
  const makeHost = createThreadPopover(cc);
  let current;
  async function open(options = {}) {
    current = makeHost(host, {env,openStore:async () => ({
      close() {}, async transact(work) { return work({get: async () => undefined}); },
    }), ...options});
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
  const button=[...host.querySelectorAll('.slot-chat-copy-btn')].find(node=>node.dataset.copyText==='exact\nreply');
  assert.ok(button,'shared renderer produced the exact copy payload');
  const nested=button.ownerDocument.createElement('span'); nested.textContent='Copy'; button.replaceChildren(nested); nested.click();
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

test('browse tab, lane identity and list scroll survive closing and reopening within one scope', async t => {
  const {host, calls, open, cc} = fixture(t);
  const source = require('../pentacle-chat-core/tests/fixtures/thread-list-preview-v1.json');
  const options = { getInventory: () => ({ inventory: source.inventory, inventoryCurrent: true }) };
  const first = await open(options);
  calls[0](source.list); await flush();
  const tabs = () => [...host.querySelectorAll('.threads-tabs button')];
  const groups = () => [...host.querySelectorAll('.threads-group')];
  assert.equal(tabs()[0].getAttribute('aria-pressed'), 'true');
  tabs()[1].click();
  assert.equal(groups()[0].getAttribute('aria-expanded'), 'true');
  groups()[0].click(); groups()[1].click();
  assert.equal(groups()[0].getAttribute('aria-expanded'), 'false');
  host.querySelector('.threads-list').scrollTop = 73;
  first.destroy();
  const second = await open(options); calls[1](source.list); await flush();
  assert.equal(tabs()[1].getAttribute('aria-pressed'), 'true');
  assert.equal(groups()[0].getAttribute('aria-expanded'), 'false');
  assert.equal(groups()[1].getAttribute('aria-expanded'), 'true');
  assert.equal(host.querySelector('.threads-list').scrollTop, 73);
  second.destroy();
  cc.threadScopeGet = async () => ({ namespace: 'a'.repeat(64), connectionGeneration: '2' });
  await open(options); calls[2](source.list); await flush();
  assert.equal(tabs()[1].getAttribute('aria-pressed'), 'true');
  assert.equal(groups()[0].getAttribute('aria-expanded'), 'false');
  assert.equal(groups()[1].getAttribute('aria-expanded'), 'true');
  assert.equal(host.querySelector('.threads-list').scrollTop, 73);
});
