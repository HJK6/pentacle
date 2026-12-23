'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createFixtureReadAdapter } = require('../renderer/next/thread_read_session');
const { readThreadList, readThreadContext } = require('../renderer/next/threads_read_model');
const { createFilingFreshness } = require('../renderer/next/thread_filing');
const { palette } = require('../pentacle-chat-core/lane_hues.json');
const flush = () => new Promise(resolve => setImmediate(resolve));
const id = 'fixture-thread';
const row = { thread_id: id, title: 'Synthetic thread', state: 'open', canonical_thread_id: id, merged_into: null };
const filing = (sequence, home_lane = 'lane-one', color_key = 'cyan') => ({ sequence, home_lane, color_key });
const inventory = { lanes: [{ lane_id: 'lane-one', title: 'Twin' }, { lane_id: 'lane-two', title: 'Twin' }] };
const options = { inventory, inventoryCurrent: true };
const list = value => ({ type: 'thread_ledger.thread.list.ok', threads: [{ ...row, filing: value }] });
const show = value => ({ type: 'thread_ledger.thread.show.ok', ...row, filing: value });
const timeline = { type: 'thread_ledger.timeline.ok', entries: [], next_key: null };

for (const { key } of palette) {
  test(`authorized ${key} requires a current exact lane and a safe sequence`, () => {
    assert.equal(readThreadList(list(filing(1, 'lane-one', key)), options)[0].hue, key);
    assert.equal(readThreadContext(show(filing(1, 'lane-two', key)), id, options).hue, key);
    for (const current of [{ inventory }, { inventoryCurrent: true, inventory: { lanes: [] } }]) {
      assert.equal(readThreadContext(show(filing(1, 'lane-one', key)), id, current).hue, 'neutral');
      assert.equal(readThreadList(list(filing(1, 'lane-one', key)), current)[0].hue, 'neutral');
    }
  });
}

for (const value of [undefined, filing(-1), filing(1.5), filing(Number.MAX_SAFE_INTEGER + 1), filing(true),
  filing('1'), filing(undefined), filing(0), filing(1, null), filing(1, 'missing'),
  filing(1, 'lane-one', 'gray'), filing(1, 'lane-one', 'unknown'), null, {},
  filing(1, 2), filing(1, 'lane-one', true)]) {
  test(`malformed or unavailable filing is neutral ${JSON.stringify(value)}`, () => {
    assert.equal(readThreadList(list(value), options)[0].hue, 'neutral');
    assert.equal(readThreadContext(show(value), id, options).hue, 'neutral');
  });
}

test('ambiguous duplicate thread and lane identities are neutral', () => {
  const value = list(filing(1)); value.threads.push({ ...row, filing: filing(1, 'lane-two', 'rose') });
  assert.deepEqual(readThreadList(value, options).map(item => item.hue), ['neutral', 'neutral']);
  assert.equal(readThreadContext(show(filing(1)), id, { inventoryCurrent: true,
    inventory: { lanes: [inventory.lanes[0], inventory.lanes[0]] } }).hue, 'neutral');
});

function fixture(filings) {
  let currentList = filing(1), currentShow = filing(1), currentInventory = options;
  const pending = [];
  let delay = false;
  const adapter = createFixtureReadAdapter({ filings, getInventory: () => currentInventory, request: async payload => {
    switch (payload.type) {
      case 'thread_ledger.thread.list': return list(currentList);
      case 'thread_ledger.thread.show': return delay ? new Promise(resolve => pending.push(resolve)) : show(currentShow);
      case 'thread_ledger.timeline': return timeline;
      default: throw new Error('Unexpected request');
    }
  } });
  return { adapter, pending, setList: value => { currentList = value; }, setShow: value => { currentShow = value; },
    delay: value => { delay = value; }, setInventory: value => { currentInventory = value; adapter.refreshInventory(); },
    hue: () => adapter.snapshot().context?.hue, refresh: () => adapter.refreshLatest({ refreshShow: true }) };
}

for (const next of [filing(2, null, 'gray'), filing(2, 'lane-two', 'chartreuse')]) {
  test(`overview advances ahead of the delayed contextual show ${next.home_lane}`, async () => {
    const x = fixture(); await x.adapter.loadList(); await x.adapter.select(id);
    assert.equal(x.hue(), 'cyan');
    x.delay(true);
    const late = x.refresh(); await flush();
    x.setList(next); await x.adapter.loadList();
    assert.equal(x.hue(), 'neutral', 'newer overview immediately neutralizes detail');
    x.pending[0](show(filing(1))); await late;
    assert.equal(x.hue(), 'neutral', 'late stale show cannot revive the hue');
    x.delay(false); x.setShow(next); await x.refresh();
    assert.equal(x.hue(), next.home_lane ? 'chartreuse' : 'neutral');
  });
}

test('newer show beats an older overview and equal sequence resolutions follow request order', async () => {
  const x = fixture(); await x.adapter.loadList(); await x.adapter.select(id);
  x.setShow(filing(3, 'lane-two', 'mint')); await x.refresh();
  assert.equal(x.hue(), 'mint');
  x.setList(filing(2)); await x.adapter.loadList();
  assert.equal(x.hue(), 'mint');
  x.setList(filing(3, 'lane-two', 'mint')); await x.adapter.loadList();
  x.delay(true); const late = x.refresh(); await flush();
  x.setList(filing(3, 'lane-two', 'rose')); await x.adapter.loadList();
  x.pending[0](show(filing(3, 'lane-two', 'mint'))); await late;
  assert.equal(x.hue(), 'rose', 'latest applicable equal-sequence resolution wins');
  x.setInventory({ ...options, inventoryCurrent: false }); assert.equal(x.hue(), 'neutral');
  x.setInventory(options); assert.equal(x.hue(), 'rose');
  x.setList(filing(3, 'lane-one', 'cyan')); await x.adapter.loadList();
  assert.equal(x.hue(), 'neutral', 'equal-sequence lane conflict is ambiguous');
  x.delay(false); x.setShow(filing(3, 'lane-one', 'cyan')); await x.refresh();
  assert.equal(x.hue(), 'cyan');
});

test('bad filing sequence neutralizes without lowering the watermark', async () => {
  const x = fixture(); await x.adapter.loadList(); await x.adapter.select(id);
  x.setShow(filing(4, 'lane-two', 'mint')); await x.refresh();
  assert.equal(x.hue(), 'mint');
  x.setShow(filing('4', 'lane-two', 'mint')); await x.refresh();
  assert.equal(x.hue(), 'neutral');
  x.setShow(filing(3)); await x.refresh();
  assert.equal(x.hue(), 'neutral');
  x.setShow(filing(4, 'lane-two', 'mint')); await x.refresh();
  assert.equal(x.hue(), 'mint');
});

test('separate overview and detail panels share the exact thread watermark until connection invalidation', async () => {
  const filings = createFilingFreshness(), detail = fixture(filings), overview = fixture(filings);
  await detail.adapter.loadList(); await detail.adapter.select(id); assert.equal(detail.hue(), 'cyan');
  detail.delay(true); const late = detail.refresh(); await flush();
  overview.setList(filing(2, null, 'gray')); await overview.adapter.loadList();
  assert.equal(detail.hue(), 'neutral');
  detail.pending[0](show(filing(1))); await late; assert.equal(detail.hue(), 'neutral');
  detail.adapter.destroy();
  const reopened = fixture(filings); await reopened.adapter.loadList(); await reopened.adapter.select(id);
  assert.equal(reopened.hue(), 'neutral', 'a fresh selection in the same socket cannot lower the watermark');
  reopened.setShow(filing(3, 'lane-two', 'rose')); await reopened.refresh(); assert.equal(reopened.hue(), 'rose');
  reopened.delay(true); const bindingLate = reopened.refresh(); await flush();
  reopened.adapter.invalidateFiling(id); assert.equal(reopened.hue(), 'neutral');
  reopened.pending[0](show(filing(4, 'lane-one', 'mint'))); await bindingLate;
  assert.equal(reopened.hue(), 'neutral', 'a response issued before the binding changed cannot paint');
  reopened.delay(false); reopened.setShow(filing(3, 'lane-two', 'rose')); await reopened.refresh();
  assert.equal(reopened.hue(), 'rose', 'binding invalidation also discards stale sequence advances');
  const nextScope = fixture(); await nextScope.adapter.loadList(); await nextScope.adapter.select(id);
  assert.equal(nextScope.hue(), 'cyan', 'account/connection watermark belongs to its own scope');
});

test('a malformed contextual filing cannot borrow the overview hue and older same-thread replies cannot invalidate a newer show', async () => {
  const x = fixture(); await x.adapter.loadList(); await x.adapter.select(id);
  x.setShow(filing(2, 'lane-one', 'gray')); await x.refresh(); assert.equal(x.hue(), 'neutral');
  x.setList(filing(2)); await x.adapter.loadList(); assert.equal(x.hue(), 'neutral');
  x.delay(true); const older = x.refresh(); await flush(); const newer = x.refresh(); await flush();
  x.pending[1](show(filing(3, 'lane-two', 'rose'))); await newer;
  x.pending[0](show(filing('3'))); await older;
  assert.equal(x.hue(), 'rose');
});

test('equal-sequence resolution order ignores a later request with a lower sequence', async () => {
  const x = fixture(); await x.adapter.loadList(); await x.adapter.select(id);
  x.delay(true);
  const first = x.refresh(); await flush(); const second = x.refresh(); await flush(); const third = x.refresh(); await flush();
  x.pending[2](show(filing(2, 'lane-one', 'mint'))); await third;
  x.pending[0](show(filing(3, 'lane-two', 'cyan'))); await first;
  x.pending[1](show(filing(3, 'lane-two', 'rose'))); await second;
  assert.equal(x.hue(), 'rose');
});
