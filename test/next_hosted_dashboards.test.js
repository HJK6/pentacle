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
