import { test } from 'node:test';
import assert from 'node:assert/strict';
import { decodeThreadList } from '../src/services/threadTimeline';
import type { ThreadOverview } from '../src/services/threadTimeline';
import { groupThreadsByLane } from '../src/services/threadLaneGroups';

function row(id: string, homeLane: string | null | undefined, fields: Partial<ThreadOverview> = {}): ThreadOverview {
  return {
    thread_id: id, canonical_thread_id: id, merged_into: null, title: id, state: 'open',
    ...(homeLane === undefined ? {} : { filing: { home_lane: homeLane, color_key: 'blue' } }),
    ...fields,
  };
}

function decoded(rows: readonly ThreadOverview[]) {
  const list = decodeThreadList({ type: 'thread_ledger.thread.list.ok', threads: rows });
  assert.ok(list);
  return list.threads;
}

const inventory = {
  lanes: [
    { lane_id: 'b', title: 'Same lane', hue: 'red' },
    { lane_id: 'a', title: 'Same lane', hue: 'red' },
    { lane_id: 'named-none', title: 'No lane' },
    { lane_id: 'named-unknown', title: 'Lane unavailable' },
    { lane_id: 'linked', title: 'Linked' },
    { lane_id: 'hidden', title: 'Hidden' },
  ],
};

test('lane identity distinguishes equal titles, explicit none, missing filing and each unresolved ID', () => {
  const rows = decoded([
    row('one', 'a'), row('two', 'b'), row('three', 'named-none'), row('four', null),
    row('five', 'missing-a'), row('six', undefined), row('seven', 'missing-b'),
    row('eight', 'named-unknown'),
    // Sentinel-looking IDs remain ordinary lane identities.
    row('nine', 'none'), row('ten', 'unknown'),
  ]);
  const groups = groupThreadsByLane(rows, inventory);
  assert.equal(groups.length, 10);
  assert.equal(new Set(groups.map(group => group.key)).size, 10);
  assert.deepEqual(groups.map(group => group.title), [
    'Same lane', 'Same lane', 'No lane', undefined, undefined, undefined, undefined,
    'Lane unavailable', undefined, undefined,
  ]);
  assert.deepEqual(groups.map(group => group.homeLaneId), [
    'a', 'b', 'named-none', null, 'missing-a', undefined, 'missing-b', 'named-unknown', 'none', 'unknown',
  ]);
  assert.deepEqual(groups.map(group => group.threadIds), rows.map(item => [item.thread_id]));
});

test('groups preserve visible rows, scope, filing color, first appearance and strict attention counts', () => {
  const rows = decoded([
    row('z-first', 'b', { waiting: true, filing: {
      home_lane: 'b', color_key: 'green', linked_lanes: ['a', 'linked'], goal: 'hidden',
    } }),
    row('a-second', 'a', { waiting: false }),
    row('m-merged', 'b', { state: 'finished', merged_into: 'a-second', canonical_thread_id: 'a-second' }),
    row('c-finished', 'a', { state: 'finished', waiting: true }),
    row('p-parked', 'b', { state: 'parked', waiting: false }),
    row('u-redacted', undefined),
  ]);
  Object.freeze(rows);
  rows.forEach(Object.freeze);
  const groups = groupThreadsByLane(rows, inventory);
  assert.deepEqual(groups.map(group => group.homeLaneId), ['b', 'a', undefined]);
  assert.deepEqual(groups.map(group => group.threadIds), [
    ['z-first', 'm-merged', 'p-parked'], ['a-second', 'c-finished'], ['u-redacted'],
  ]);
  assert.deepEqual(groups.map(group => group.visibleCount), [3, 2, 1]);
  assert.deepEqual(groups.map(group => group.waitingCount), [1, 1, 0]);
  assert.deepEqual(groups.map(group => group.colorKey), ['green', 'blue', undefined]);
  assert.strictEqual(groups[0].rows[0], rows[0]);
  assert.strictEqual(groups[0].rows[1], rows[2]);
  assert.strictEqual(groups[0].rows[2], rows[4]);
  assert.strictEqual(groups[1].rows[0], rows[1]);
  assert.strictEqual(groups[1].rows[1], rows[3]);
  assert.strictEqual(groups[2].rows[0], rows[5]);
  assert.deepEqual(rows.map(item => item.thread_id), [
    'z-first', 'a-second', 'm-merged', 'c-finished', 'p-parked', 'u-redacted',
  ]);

  // The caller has already selected a scope. Only its supplied rows count.
  const attentionRows = decoded([rows[0], rows[3]]);
  const attention = groupThreadsByLane(attentionRows, inventory);
  assert.deepEqual(attention.map(group => group.threadIds), [['z-first'], ['c-finished']]);
  assert.deepEqual(attention.map(group => group.visibleCount), [1, 1]);
  assert.deepEqual(attention.map(group => group.waitingCount), [1, 1]);
  assert.deepEqual(groupThreadsByLane([], inventory), []);
});

test('inventory-only refresh renames and expires titles with stable keys and original row identities', () => {
  const rows = decoded([row('one', 'a'), row('two', 'missing-a'), row('three', null), row('four', undefined)]);
  const original = groupThreadsByLane(rows, inventory);
  const renamed = groupThreadsByLane(rows, { lanes: [
    { lane_id: 'a', title: 'Renamed' }, { lane_id: 'missing-a', title: 'Now visible' },
  ] });
  const expired = groupThreadsByLane(rows, undefined);
  const partial = groupThreadsByLane(rows, { lanes: [{ lane_id: 'a', title: '' }] });
  for (const refreshed of [renamed, expired, partial]) {
    assert.deepEqual(refreshed.map(group => group.key), original.map(group => group.key));
    assert.deepEqual(refreshed.map(group => group.threadIds), original.map(group => group.threadIds));
    assert.deepEqual(refreshed.map(group => group.visibleCount), [1, 1, 1, 1]);
    refreshed.forEach((group, i) => assert.strictEqual(group.rows[0], rows[i]));
  }
  assert.deepEqual(renamed.map(group => group.title), ['Renamed', 'Now visible', undefined, undefined]);
  assert.deepEqual(expired.map(group => group.title), [undefined, undefined, undefined, undefined]);
  assert.deepEqual(partial.map(group => group.title), [undefined, undefined, undefined, undefined]);
  assert.equal(original[0].title, 'Same lane');

  const changedList = groupThreadsByLane(decoded([rows[1]]), inventory);
  assert.deepEqual(changedList.map(group => group.threadIds), [['two']]);
  assert.equal(changedList[0].key, original[1].key);
});
