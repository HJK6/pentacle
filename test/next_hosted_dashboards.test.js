'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createHostedDashboards, hostedEntries } = require('../renderer/next/hosted_dashboards');

const catalog = {
  boards: [
    { id: 'design', name: 'Mockups', kind: 'built-in' },
    { id: 'example-a', name: 'Example A', kind: 'hosted-view', hosted: { url: 'https://a.example-tailnet.ts.net:8444/a/' } },
    { id: 'example-hidden', name: 'Hidden', kind: 'hosted-view', visible: false, hosted: { url: 'https://a.example-tailnet.ts.net:8444/h/' } },
    { id: 'example-b', name: 'Example B', kind: 'hosted-view', hosted: { url: 'https://b.example-tailnet.ts.net:8444/' } },
  ],
};

test('hosted entries are the visible hosted views in catalog order', () => {
  assert.deepEqual(hostedEntries(catalog).map(entry => entry.id), ['example-a', 'example-b']);
  assert.deepEqual(hostedEntries(null), []);
});

test('no configured catalog means no hosted state and no read', async () => {
  let reads = 0;
  const hosted = createHostedDashboards({ specId: null, loader: { refresh: () => { reads++; } } });
  await hosted.read();
  assert.equal(hosted.state, null);
  assert.equal(reads, 0);
});

test('entries follow the loader: an outage keeps its cached catalog, a removed catalog empties them, a throw keeps them', async () => {
  const replies = [{ status: 'ready', catalog }, { status: 'unavailable', catalog, cached: true }, Promise.reject(new Error('down')),
    { status: 'unavailable', catalog: null }, { status: 'ready', catalog }];
  let changes = 0;
  const hosted = createHostedDashboards({ specId: 'spec', loader: { refresh: () => replies.shift() }, onChange: () => changes++ });
  assert.deepEqual(hosted.state, { entries: [], failed: false });
  await hosted.read();
  assert.deepEqual(hosted.state.entries.map(entry => entry.name), ['Example A', 'Example B']);
  assert.equal(hosted.state.failed, false);
  assert.equal(hosted.find('example-b').url, 'https://b.example-tailnet.ts.net:8444/');
  await hosted.read();
  assert.deepEqual(hosted.state, { entries: hostedEntries(catalog), failed: true });
  await hosted.read();
  assert.deepEqual(hosted.state, { entries: hostedEntries(catalog), failed: true });
  await hosted.read();
  assert.deepEqual(hosted.state, { entries: [], failed: true });
  assert.equal(hosted.find('example-b'), null);
  await hosted.read();
  assert.deepEqual(hosted.state, { entries: hostedEntries(catalog), failed: false });
  assert.equal(changes, 5);
});

test('concurrent reads share one request', async () => {
  let reads = 0;
  const hosted = createHostedDashboards({ specId: 'spec', loader: { refresh: async () => { reads++; return { status: 'ready', catalog }; } } });
  await Promise.all([hosted.read(), hosted.read()]);
  assert.equal(reads, 1);
});

const { dashboardChoices } = require('../renderer/next/dashboard_choices');

test('catalog frames and a reconnect read again, and a change during a read queues one more read', async () => {
  const settle = () => new Promise(resolve => setImmediate(resolve));
  const pending = [];
  const hosted = createHostedDashboards({ specId: 'spec', loader: { refresh: () => new Promise(resolve => pending.push(resolve)) } });
  const frame = (type, extra = {}) => hosted.frame({ type, asset_id: 'dashboard-catalog', spec_id: 'spec', ...extra });
  for (const other of [{ asset_id: 'other-asset' }, { spec_id: 'other-spec' }]) frame('asset.update', other);
  hosted.frame({ type: 'asset.created', asset_id: 'dashboard-catalog', spec_id: 'spec' });
  hosted.frame({ connected: false });
  await settle();
  assert.equal(pending.length, 0, 'other assets, other specs and other frames do not read');
  frame('asset.update');
  await settle();
  assert.equal(pending.length, 1);
  frame('asset.update'); frame('asset.removed');
  await settle();
  assert.equal(pending.length, 1, 'changes during a read wait for it');
  pending.shift()({ status: 'ready', catalog: { boards: [] } });
  await settle();
  assert.equal(pending.length, 1, 'then exactly one more read');
  pending.shift()({ status: 'ready', catalog });
  await settle();
  assert.deepEqual(hosted.state.entries.map(entry => entry.id), ['example-a', 'example-b'], 'the later answer wins');
  assert.equal(pending.length, 0);
  frame('asset.removed');
  await settle();
  pending.shift()({ status: 'unavailable', catalog: null });
  await settle();
  assert.deepEqual(hosted.state.entries, [], 'a removed catalog empties the entries');
  hosted.frame({ type: '__reconnect' });
  await settle();
  assert.equal(pending.length, 1, 'a reconnect reads again');
  pending.shift()({ status: 'ready', catalog });
  await settle();
  hosted.frame({ type: 'snapshot', connected: true });
  await settle();
  assert.equal(pending.length, 1, 'and so does a fresh connection');
  createHostedDashboards({ specId: null, loader: { refresh: () => assert.fail('no catalog configured') } })
    .frame({ type: 'asset.update', asset_id: 'dashboard-catalog', spec_id: null });
});

test('the menu lists Design and appends hosted entries in catalog order', () => {
  const hosted = { entries: hostedEntries(catalog), failed: false };
  const rows = dashboardChoices(1440, 'hosted:example-b', { hosted });
  assert.deepEqual(rows.map(row => row.name), ['Design', 'Example A', 'Example B']);
  assert.deepEqual(rows.filter(row => row.active).map(row => row.hostedId), ['example-b']);
  assert.deepEqual(dashboardChoices(1440, 'design:/next/design', { hosted }).filter(row => row.active).map(row => row.name), ['Design']);
  assert.deepEqual(dashboardChoices(1440, null, { hosted: null }).map(row => row.name), ['Design']);
});

test('a failed catalog read adds one explicit Retry row after the entries it still has', () => {
  const rows = dashboardChoices(1440, null, { hosted: { entries: hostedEntries(catalog).slice(0, 1), failed: true } });
  assert.deepEqual(rows.map(row => row.name), ['Design', 'Example A', 'Hosted dashboards unavailable. Retry']);
  assert.equal(rows.filter(row => row.retry).length, 1);
  assert.equal(rows.at(-1).active, false);
});

test('a mounted board with a refresh interval asks for its data at mount and every interval, and stops when it is closed or replaced', async () => {
  const settle = () => new Promise(resolve => setImmediate(resolve));
  const timers = new Map(), polls = [], updates = [];
  let next = 0;
  const board = id => ({ id, name: id, kind: 'web-adapter', pollInterval: 30000,
    mount: (container, ctx) => ({ id, target: ctx.target }), unmount: () => {},
    pollFn: async refs => { polls.push(refs.id); return refs.answer ? refs.answer() : { reading: polls.length }; },
    update: (refs, value) => { updates.push([refs.id, value]); } });
  const boards = [board('example-poll'), board('example-other')];
  const hosted = createHostedDashboards({ specId: 'spec',
    loader: { refresh: async () => ({ status: 'ready', catalog: { boards } }), merge: () => ({ boards }) },
    timers: { setInterval: (fn, ms) => { timers.set(++next, { fn, ms }); return next; }, clearInterval: id => { timers.delete(id); } } });
  await hosted.read();
  const first = hosted.mountAdapter('example-poll', {}, { target: [] });
  await settle();
  assert.deepEqual(polls, ['example-poll'], 'asked for data at mount');
  assert.deepEqual(updates, [['example-poll', { reading: 1 }]]);
  assert.deepEqual([...timers.values()].map(timer => timer.ms), [30000]);
  const [[firstId, firstTimer]] = timers;
  firstTimer.fn();
  await settle();
  assert.deepEqual(polls, ['example-poll', 'example-poll'], 'asked again after the interval');
  assert.deepEqual(updates.at(-1), ['example-poll', { reading: 2 }]);
  // Replaced: the shell closes the open board before it mounts the next one.
  let late;
  first.refs.answer = () => new Promise(resolve => { late = resolve; });
  firstTimer.fn();
  hosted.unmountAdapter(first);
  assert.equal(timers.has(firstId), false, 'closing stops the interval');
  late({ reading: 'late' });
  firstTimer.fn();
  await settle();
  assert.equal(polls.length, 3, 'nothing polls after the board is closed');
  assert.equal(updates.length, 2, 'a read still out when it closed does not reach the board');
  const second = hosted.mountAdapter('example-other', {}, { target: ['project'] });
  await settle();
  assert.deepEqual(polls.slice(3), ['example-other']);
  assert.equal(timers.size, 1);
  hosted.unmountAdapter(second);
  assert.equal(timers.size, 0);
});

const { JSDOM } = require('jsdom');
const catalogLoader = require('../renderer/dashboards/catalog_loader.js');
const { adapterCatalog, fixtureAdapter, handTimers } = require('./fixtures/web_adapter_support');

test('a tick while a read is out reads nothing, and an error answer or a throwing read never reaches update while the next tick reads again', async () => {
  const settle = () => new Promise(resolve => setImmediate(resolve));
  const timers = handTimers(), reads = [], updates = [];
  let mounts = 0, release;
  const answers = [() => new Promise(resolve => { release = resolve; }), () => ({ error: 'synthetic outage' }),
    () => { throw new Error('synthetic throw'); }, () => ({ reading: 'after' })];
  const boards = [{ id: 'example-poll', name: 'Example', kind: 'web-adapter', pollInterval: 30000,
    mount: () => ({ mount: ++mounts }), unmount: () => {},
    pollFn: async refs => { reads.push(refs.mount); return answers.shift()(); }, update: (refs, value) => { updates.push(value); } }];
  const hosted = createHostedDashboards({ specId: 'spec', timers,
    loader: { refresh: async () => ({ status: 'ready', catalog: { boards } }), merge: () => ({ boards }) } });
  await hosted.read();
  hosted.mountAdapter('example-poll', {}, {});
  timers.tick();
  await settle();
  assert.deepEqual(reads, [1], 'the tick while the first read is out reads nothing');
  release({ reading: 'first' });
  await settle();
  for (let tick = 0; tick < 3; tick++) { timers.tick(); await settle(); }
  assert.deepEqual(reads, [1, 1, 1, 1], 'each tick after an error answer or a throw reads again, from the same board');
  assert.deepEqual(updates, [{ reading: 'first' }, { reading: 'after' }]);
  assert.equal(timers.active.size, 1);
});

test('through the real loader a failed read keeps the board, the next good answer is drawn in it, and closing unmounts it', async () => {
  const settle = () => new Promise(resolve => setImmediate(resolve));
  const { window } = new JSDOM('<main></main>', { url: 'https://example.test' });
  const adapter = fixtureAdapter(window, [{ error: 'synthetic outage' }, new Error('synthetic throw'), { reading: 'fixture reading' }]);
  const cc = { assetList: async () => ({ assets: [{ asset_id: 'dashboard-catalog', content_type: 'dashboard-catalog', stream_id: 'example' }] }),
    assetGet: async () => ({ asset: { body: adapterCatalog } }) };
  const timers = handTimers();
  const hosted = createHostedDashboards({ specId: 'spec', timers, loader: catalogLoader.createLoader({ root: window, cc, storage: null }) });
  await hosted.read();
  const container = window.document.querySelector('main');
  const alert = () => container.querySelector('[role="alert"]')?.textContent ?? null;
  const mounted = hosted.mountAdapter('example-board', container, { target: [] });
  await settle();
  const shown = container.querySelector('output');
  assert.equal(alert(), null, 'no card in place of the board');
  timers.tick();
  await settle();
  assert.equal(alert(), null);
  assert.equal(adapter.reads, 2, 'one new try per interval');
  timers.tick();
  await settle();
  assert.equal(alert(), null);
  assert.equal(container.querySelector('output'), shown, 'the board that was there');
  assert.equal(shown.textContent, 'fixture reading', 'the next good answer is drawn');
  assert.equal(container.dataset.boardState, 'ready');
  assert.deepEqual(adapter.updates, [{ reading: 'fixture reading' }]);
  assert.equal(adapter.mounts.length, 1);
  assert.equal(timers.active.size, 1, 'never a second interval');
  hosted.unmountAdapter(mounted);
  assert.deepEqual(adapter.unmounts, adapter.mounts);
  assert.equal(timers.active.size, 0);
  window.close();
});

test('after a failed read the value is on the page once and without a card, even when the adapter appends', async () => {
  const settle = () => new Promise(resolve => setImmediate(resolve));
  const { window } = new JSDOM('<main></main>', { url: 'https://example.test' });
  const adapter = fixtureAdapter(window, [{ error: 'synthetic outage' }, { reading: 'fixture reading' }], { append: true });
  const cc = { assetList: async () => ({ assets: [{ asset_id: 'dashboard-catalog', content_type: 'dashboard-catalog', stream_id: 'example' }] }),
    assetGet: async () => ({ asset: { body: adapterCatalog } }) };
  const timers = handTimers();
  const hosted = createHostedDashboards({ specId: 'spec', timers, loader: catalogLoader.createLoader({ root: window, cc, storage: null }) });
  await hosted.read();
  const container = window.document.querySelector('main');
  const mounted = hosted.mountAdapter('example-board', container, { target: [] });
  await settle();
  assert.equal(container.querySelectorAll('[role="alert"]').length, 0);
  timers.tick();
  await settle();
  assert.equal(container.querySelectorAll('[role="alert"]').length, 0);
  assert.deepEqual([...container.children].map(node => [node.tagName, node.textContent]), [['OUTPUT', 'fixture reading']], 'the value is on the page exactly once');
  hosted.unmountAdapter(mounted);
  window.close();
});

for (const [name, card, fault] of [
  ['did not load', /^Board failed to load: integrity or load error/, window => {
    const head = window.document.head, append = head.appendChild;
    let broken = true;
    head.appendChild = tag => {
      if (!broken || !tag.src) return append(tag);
      broken = false; queueMicrotask(() => tag.onerror());
      return tag;
    };
  }],
  ['broke while it drew an answer', 'Board failed to load: synthetic draw', (window, adapter) => {
    const draw = adapter.update;
    adapter.update = () => { adapter.update = draw; throw new Error('synthetic draw'); };
  }],
]) test(`a board that ${name} is mounted again at its interval into an empty container, and then stays`, async () => {
  const settle = async () => { for (let turn = 0; turn < 5; turn++) await new Promise(resolve => setImmediate(resolve)); };
  const { window } = new JSDOM('<main></main>', { url: 'https://example.test' });
  const adapter = fixtureAdapter(window, [1, 2, 3].map(count => ({ reading: `fixture reading ${count}` })), { append: true });
  fault(window, adapter);
  const cc = { assetList: async () => ({ assets: [{ asset_id: 'dashboard-catalog', content_type: 'dashboard-catalog', stream_id: 'example' }] }),
    assetGet: async () => ({ asset: { body: adapterCatalog } }) };
  const timers = handTimers();
  const hosted = createHostedDashboards({ specId: 'spec', timers, loader: catalogLoader.createLoader({ root: window, cc, storage: null }) });
  await hosted.read();
  const container = window.document.querySelector('main');
  const mounted = hosted.mountAdapter('example-board', container, { target: [] });
  await settle();
  const alert = container.querySelector('[role="alert"]').textContent, before = adapter.mounts.length;
  if (typeof card === 'string') assert.equal(alert, card); else assert.match(alert, card);
  timers.tick();
  await settle();
  assert.equal(adapter.mounts.length, before + 1);
  assert.equal(container.dataset.boardState, 'ready');
  assert.deepEqual([...container.children].map(node => node.tagName), ['OUTPUT'], 'the board alone, no card beside it');
  const shown = container.firstChild;
  assert.match(shown.textContent, /^fixture reading/);
  timers.tick();
  await settle();
  assert.equal(container.firstChild, shown, 'a board that is up stays');
  assert.equal(adapter.mounts.length, before + 1);
  hosted.unmountAdapter(mounted);
  assert.equal(adapter.unmounts.at(-1), adapter.mounts.at(-1));
  assert.equal(timers.active.size, 0);
  window.close();
});
