'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createHouseholdStore } = require('../renderer/household/store');
const { FakeHousehold, fakeClock, flush, rpcError } = require('./fixtures/household_support');

function setup() {
  const clock = fakeClock(), server = new FakeHousehold(), store = createHouseholdStore(clock);
  store.configure({ household: server.handle });
  return { clock, server, store };
}

test('a failed first poll has no data, a later failure keeps the last good snapshot', async () => {
  const { store, server, clock } = setup();
  server.overrides.set('household.snapshot', () => rpcError('unauthorized'));
  assert.deepEqual(await store.refresh(), { error: 'unauthorized' });
  assert.equal(store.getState().status, 'unauthorized');
  assert.equal(store.getState().snapshot, null);
  server.overrides.clear();
  assert.equal((await store.refresh()).ok, true);
  const previous = store.getState().snapshot;
  assert.ok(previous);
  server.overrides.set('household.snapshot', () => rpcError('unavailable'));
  assert.deepEqual(await store.refresh(), { error: 'unavailable' });
  assert.equal(store.getState().status, 'unavailable');
  assert.equal(store.getState().snapshot, previous);
  await clock.advance(90000);
  assert.equal(server.reads().length, 3, 'only the caller schedules polls');
});

test('a detached listener gets no late update and a newer poll wins across subscriptions', async () => {
  const { store, server } = setup();
  let release;
  server.overrides.set('household.snapshot', fields => new Promise(resolve => {
    release = () => resolve(server.apply('household.snapshot', fields));
  }));
  let oldUpdates = 0, newUpdates = 0;
  const stop = store.attach(() => oldUpdates++);
  const pending = store.refresh();
  stop();
  server.overrides.clear();
  const detach = store.attach(() => newUpdates++);
  assert.equal((await store.refresh()).ok, true);
  const current = store.getState().snapshot;
  release();
  assert.equal((await pending).ok, true);
  assert.equal(store.getState().snapshot, current);
  assert.equal(oldUpdates, 0);
  assert.equal(newUpdates, 1);
  assert.equal(server.reads().length, 2);
  detach();
});

test('each poll settles while an unknown mutation continues its own readback after detach', async () => {
  const { store, server, clock } = setup();
  await store.refresh();
  server.overrides.set('household.item.add', () => rpcError('unknown_outcome'));
  server.overrides.set('household.snapshot', () => rpcError('unavailable'));
  let updates = 0;
  const unsubscribe = store.subscribe(() => updates++);
  const mutation = store.addItem('tasks', 'Synthetic pending item');
  await flush();
  const reads = server.reads().length;
  assert.deepEqual(await store.refresh(), { error: 'unavailable' });
  assert.equal(server.reads().length, reads + 1);
  assert.equal(store.getState().unresolved, 1);
  unsubscribe();
  const before = updates;
  server.overrides.clear();
  await clock.advance(6000);
  assert.equal(await mutation, 'not_saved');
  assert.equal(store.getState().unresolved, 0);
  assert.equal(updates, before);
  assert.equal(server.mutations().length, 1);
  assert.equal(server.reads().length, reads + 2);
});
