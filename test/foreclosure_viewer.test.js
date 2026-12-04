'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { createForeclosureViewer, stageRows } = require('../renderer/next/foreclosure_viewer');

const counts = { raw: 19, intake: 14, matched: 6, held: 1, qualified: 3 };
const byId = (stage, extra = {}) => Object.fromEntries(stageRows({ stage, counts, ...extra }).map(row => [row.id, row]));

test('only the actual active stage moves and each card shows a measured count', () => {
  const scraping = byId('scraping');
  assert.equal(scraping.scrape.state, 'running');
  assert.equal(scraping.scrape.current, true);
  assert.equal(scraping.scrape.detail, '19 notices');
  assert.equal(scraping.match.state, 'waiting');
  const wait = byId('awaiting_propertyradar');
  assert.equal(wait.match.state, 'awaiting');
  assert.equal(wait.match.current, true);
  assert.equal(wait.match.detail, '6 matched');
  assert.equal(wait.qualify.state, 'waiting');
  const qualify = byId('qualifying');
  assert.equal(qualify.match.state, 'complete');
  assert.equal(qualify.qualify.state, 'running');
  assert.equal(qualify.qualify.detail, '3 qualified');
});

test('verified, held, sent, failed and zero-eligible cases do not imply a paid stage', () => {
  const csv = { state: 'verified', row_count: 3 };
  assert.equal(byId('verified', { csv, delivery: { state: 'pending' } }).delivery.state, 'awaiting');
  assert.equal(byId('verified', { csv, delivery: { state: 'held' } }).delivery.state, 'waiting_email');
  assert.equal(byId('verified', { csv, delivery: { state: 'failed' } }).delivery.state, 'failed');
  const sent = byId('verified', { csv, delivery: { state: 'sent', row_count: 3 } });
  assert.equal(sent.csv.state, 'complete');
  assert.equal(sent.delivery.state, 'complete');
  assert.equal(sent.delivery.detail, '3 rows sent');
  assert.deepEqual(Object.keys(sent), ['scrape', 'match', 'qualify', 'csv', 'delivery']);

  const zero = byId('zero_eligible', { counts: { raw: 0, intake: 0, matched: 0, qualified: 0 } });
  assert.equal(zero.match.state, 'waiting');
  assert.equal(zero.csv.detail, 'No eligible leads');
  const blocked = byId('blocked');
  assert(Object.values(blocked).every(row => !row.current && row.state !== 'running'));
});

test('a malformed source preserves the last batch and the next poll recovers', async t => {
  const { JSDOM } = require('jsdom');
  const { window } = new JSDOM('<main></main>');
  global.document = window.document;
  t.after(() => { delete global.document; window.close(); });
  const root = window.document.querySelector('main');
  const batches = [
    { batch_id: 'first', sources: [{ source_id: 'county' }] },
    { batch_id: 'broken', sources: [null] },
    { batch_id: 'next', sources: [] },
  ];
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const viewer = createForeclosureViewer(root, async () => ({ ok: true, state: batches.shift() }));
  t.after(() => viewer.hide());
  viewer.show();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(root.querySelector('h2').textContent, 'Batch first');

  t.mock.timers.tick(10_000);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(root.querySelector('h2').textContent, 'Batch first');
  assert.equal(root.querySelector('tbody th').textContent, 'county');
  assert.match(root.querySelector('[role=status]').textContent, /Refresh failed/);

  t.mock.timers.tick(10_000);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(root.querySelector('h2').textContent, 'Batch next');
  assert.equal(root.querySelector('[role=status]').textContent, '');
});
