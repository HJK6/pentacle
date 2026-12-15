'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { normalizeWorkLanesInventory } = require('../pentacle-chat-core/src/services/workLanes.ts');
const { readableDots, readableRoad, readableCardGoals, readableHomeCounts } = require('../pentacle-chat-core/src/services/readableLanes.ts');
const { readableLaneSections } = require('../pentacle-chat-core/src/services/lanesMap.ts');
const { countsTuple, laneEntries, laneInputs, laneView } = require('../renderer/next/lanes_input');
const frame = require('./fixtures/lanes_input_frame.json');
const expected = require('./fixtures/lanes_input_expected.json');

const inventory = normalizeWorkLanesInventory(frame);
const byId = id => inventory.lanes.find(lane => lane.lane_id === id);
const inputs = laneInputs(inventory.lanes, {});
const inputOf = id => inputs.find(input => input.source.lane_id === id);
const goalIds = (lane, stops) => stops.map(stop => stop.goal.goal_id);

test('input: one raw frame and question state give the class, counts, needs-you marks, order and dots the shared rules give the phone for the same frame', () => {
  assert.ok(inventory);
  for (const row of expected.rows) {
    const input = inputOf(row.id);
    assert.equal(input.cls, row.cls, `${row.id} class`);
    assert.equal(input.question, row.question, `${row.id} needs you`);
    const road = readableRoad(input.lane, { legacy: true });
    assert.deepEqual(readableDots(input.lane, road), row.dots, `${row.id} dots`);
    assert.deepEqual(goalIds(input.lane, readableCardGoals(input.lane, road)), row.cardGoals.map(id => id ?? null), `${row.id} card goals`);
    assert.equal(input.lane.goal_counts ? input.lane.goal_counts[0] : 0, row.more, `${row.id} moving count`);
  }
  assert.deepEqual(readableHomeCounts(inputs.map(input => input.cls)), expected.counts);
  const entries = laneEntries(inventory, inputs);
  assert.deepEqual(entries.map(entry => ({ id: entry.id, cls: entry.cls, question: entry.question, stamp: entry.stamp, lanes: entry.lanes.map(item => item.lane.lane_id) })), expected.entries);
  assert.deepEqual(readableLaneSections(entries).map(section => ({ cls: section.cls, ids: section.entries.map(entry => entry.id) })), expected.sections);
});

test('input: a lane with a working seat and no working letter is working, and a member question makes needs you', () => {
  const seat = inputOf('wl-seat');
  assert.ok(!/w/.test(`${seat.lane.goal_classes ?? ''}${seat.lane.goal_road ?? ''}`));
  assert.equal(seat.working, true);
  assert.equal(seat.cls, 'working');
  assert.equal(inputOf('wl-question').question, true);
  assert.equal(inputOf('wl-noroad').question, false);
  const asked = laneInputs(inventory.lanes, { byLane: { 'wl-noroad': [{ id: 'q' }] } });
  assert.equal(asked.find(input => input.source.lane_id === 'wl-noroad').question, true);
});

test("input: the web normalizer's object counts turn back into the tuple the wire carried", () => {
  const source = frame.lanes.find(lane => lane.lane_id === 'wl-seat');
  assert.deepEqual(byId('wl-seat').goal_counts, { moving: 1, blocked: 0, queued: 1, done: 0 });
  assert.deepEqual(laneView(byId('wl-seat')).goal_counts, source.goal_counts);
  assert.deepEqual(countsTuple([1, 2, 3, 4]), [1, 2, 3, 4]);
  assert.equal(countsTuple(null), undefined);
});

test('input: for a missing road and for a road the web normalizer made null nothing throws and the pips equal readableDots: one per sent goal, the count of goals not sent, and none for a lane with no goals', () => {
  assert.equal(byId('wl-badroad').goal_road, null);
  assert.equal(byId('wl-badroad').default_goal ?? null, null);
  const bad = inputOf('wl-badroad').lane;
  assert.equal(bad.goal_road, undefined);
  assert.equal('default_goal' in bad, false);
  assert.deepEqual(readableDots(bad), { dots: ['next'], more: 0 });
  const noRoad = inputOf('wl-noroad').lane;
  assert.equal(noRoad.goal_road, undefined);
  assert.deepEqual(readableDots(noRoad), { dots: ['moving', 'next'], more: 1 });
  assert.deepEqual(readableDots(inputOf('wl-idle').lane), { dots: [], more: 0 });
});
