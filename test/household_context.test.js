'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { householdStore } = require('../renderer/household/store');
const selectors = require('../renderer/household/selectors');
const { FakeHousehold, TODAY } = require('./fixtures/household_support');

test('Lists and Calendar share one lazily configured snapshot through the public store', async () => {
  const server = new FakeHousehold();
  const calendar = require('../renderer/household/store').householdStore;
  assert.equal(calendar, householdStore);
  assert.equal(calendar.getState().snapshot, null);
  householdStore.configure({ household: server.handle });
  assert.deepEqual(server.calls, []);

  const seen = [];
  const unsubscribe = calendar.subscribe(() => seen.push(calendar.getState()));
  try {
    assert.deepEqual(await householdStore.load('2054-10'), { ok: true, server_now: TODAY + 'T23:39:00Z' });
    assert.deepEqual(server.calls, [{ verb: 'household.snapshot', fields: { month: '2054-10' } }]);
    assert.equal(seen.length, 2);
    assert.equal(seen[0].month, '2054-10');
    assert.equal(seen[0].snapshot, null);
    const { snapshot } = seen[1];
    assert.equal(snapshot, householdStore.getState().snapshot);
    assert.deepEqual(selectors.todayEvents(snapshot).map(row => row.id), [101, 102, 103, 104]);
    assert.deepEqual(selectors.criticalItems(snapshot).map(row => row.item.id), [2, 4, 1, 6, 10, 20]);
  } finally {
    unsubscribe();
  }
});
