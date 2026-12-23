'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createLaneReads } = require('../renderer/next/lane_reads');

// Invented names only. A lane read with slices is its own one-member read, held under the inventory's pair of version and
// detail revision, never merged into the lane's detail.
const LANE_ID = 'lane_orchard';
const REV_A = 'a'.repeat(64);
const REV_B = 'b'.repeat(64);
const REV_C = 'c'.repeat(64);

function lane(revision = REV_A, version = 1) {
  return { lane_id: LANE_ID, detail_revision: revision, version, goals: [], goals_total: 0 };
}

function inventory(item) {
  return { lanes: item ? [item] : [] };
}

function detail(revision = REV_A, version = 1, extra = {}) {
  return {
    type: 'work_lanes.show.ok', lane: { lane_id: LANE_ID, version, members: [] },
    projection: { lane_id: LANE_ID, goals: [], goals_total: 0, members: [], members_total: 0, members_next: null },
    members: [], members_total: 0, members_next: null, detail_revision: revision, ...extra,
  };
}

function sliced(links = { g1: 'sl-pears' }, revision = REV_A, version = 1) {
  return detail(revision, version, { slices: [{ lane_id: LANE_ID, slice_id: 'sl-pears', name: 'Pears' }], slice_links: links });
}

/** A show whose every call waits until the test answers it. */
function pendingShow() {
  const calls = [];
  const show = (laneId, options) => new Promise((resolve, reject) => calls.push({ laneId, options, resolve, reject }));
  return { calls, show, slices: () => calls.filter(call => call.options.withSlices), details: () => calls.filter(call => !call.options.withSlices) };
}

// The base has none of the slices methods: these keep a red run on what the reads do, not on a missing method.
const askSlices = (reads, laneId) => reads.requestSlices?.(laneId);
const sliceState = (reads, laneId) => reads.getSlices?.(laneId) ?? { status: 'idle', slices: null, waiting: false };
const lost = reads => reads.disconnected?.();
/** The read that went out, asserted first, so a read that never went out fails as such. */
function sent(calls, index) {
  assert.ok(calls[index], `read ${index + 1} went out`);
  return calls[index];
}
const settle = () => new Promise(resolve => setImmediate(resolve));

function setup(t, extra = {}) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let clock = 1000;
  const io = pendingShow();
  const reads = createLaneReads({ show: io.show, now: () => clock, ...extra });
  let emits = 0;
  reads.subscribe(() => { emits += 1; });
  return { io, reads, tick: ms => { clock += ms; t.mock.timers.tick(ms); }, timersOnly: ms => t.mock.timers.tick(ms), clockOnly: ms => { clock += ms; }, emits: () => emits };
}

test('the slices read asks for one member with slices and no cursor or filter key, started beside the detail read', async t => {
  const { io, reads } = setup(t);
  reads.updateInventory(inventory(lane()));
  void reads.requestMembers(LANE_ID); askSlices(reads, LANE_ID);
  assert.equal(io.calls.length, 2, 'the detail read and the slices read go out together');
  assert.deepEqual(sent(io.slices(), 0).options, { membersLimit: 1, withSlices: true });
  assert.equal(sent(io.details(), 0).options.withSlices, undefined, 'the detail read never asks for slices');
  askSlices(reads, LANE_ID);
  assert.equal(io.slices().length, 1, 'a read in flight is not asked twice');
});

test('detail first then slices: the first draw waits for the answer, and it is held', async t => {
  const { io, reads } = setup(t);
  reads.updateInventory(inventory(lane()));
  void reads.requestMembers(LANE_ID); askSlices(reads, LANE_ID);
  assert.equal(sliceState(reads, LANE_ID).waiting, true, 'the detail is not ready: still waiting');
  sent(io.details(), 0).resolve(detail()); await settle();
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'held');
  assert.equal(sliceState(reads, LANE_ID).waiting, true, 'detail ready, slices out, inside two seconds: waiting');
  sent(io.slices(), 0).resolve(sliced()); await settle();
  const state = sliceState(reads, LANE_ID);
  assert.equal(state.waiting, false);
  assert.equal(state.status, 'held');
  assert.deepEqual(state.slices.slices, [{ slice_id: 'sl-pears', name: 'Pears' }]);
  assert.equal(state.slices.links.get('g1'), 'sl-pears');
});

test('slices first then detail: the answer is held before the detail arrives and nothing waits after it', async t => {
  const { io, reads } = setup(t);
  reads.updateInventory(inventory(lane()));
  void reads.requestMembers(LANE_ID); askSlices(reads, LANE_ID);
  sent(io.slices(), 0).resolve(sliced()); await settle();
  assert.equal(sliceState(reads, LANE_ID).status, 'held');
  assert.equal(sliceState(reads, LANE_ID).waiting, false);
  sent(io.details(), 0).resolve(detail()); await settle();
  assert.equal(sliceState(reads, LANE_ID).slices.slices.length, 1);
});

test('a warm detail with no held answer waits; a held answer of the same pair does not and is not read again', async t => {
  const { io, reads, tick } = setup(t);
  reads.updateInventory(inventory(lane()));
  void reads.requestMembers(LANE_ID);
  assert.equal(io.slices().length, 1, 'the slices read starts with the lane-level detail read');
  sent(io.details(), 0).resolve(detail()); sent(io.slices(), 0).resolve(sliced()); await settle();
  // After a reconnect the detail is still held and the slices are read again: that read is later than the detail.
  tick(10000);
  reads.disconnected(); reads.updateInventory(inventory(lane()));
  assert.equal(io.slices().length, 2, 'the reconnect reads the slices again');
  askSlices(reads, LANE_ID);
  assert.equal(sliceState(reads, LANE_ID).waiting, true, 'the detail was ready before the read: the wait starts with the read');
  tick(1999);
  assert.equal(sliceState(reads, LANE_ID).waiting, true);
  sent(io.slices(), 1).resolve(sliced()); await settle();
  askSlices(reads, LANE_ID);
  assert.equal(io.slices().length, 2, 'a held answer of the same pair is not read again');
  assert.equal(sliceState(reads, LANE_ID).waiting, false);
  reads.updateInventory(inventory({ ...lane(), title: 'Presence only' }));
  assert.equal(io.slices().length, 2, 'an inventory push with the same pair reads nothing');
});

test('the wait ends two seconds after the detail is ready, the page is told, and a late answer is applied once', async t => {
  const { io, reads, tick, emits } = setup(t);
  reads.updateInventory(inventory(lane()));
  void reads.requestMembers(LANE_ID); askSlices(reads, LANE_ID);
  tick(5000);
  assert.equal(sliceState(reads, LANE_ID).waiting, true, 'no deadline runs before the detail is ready');
  sent(io.details(), 0).resolve(detail()); await settle();
  const before = emits();
  tick(1999);
  assert.equal(sliceState(reads, LANE_ID).waiting, true);
  tick(1);
  assert.equal(sliceState(reads, LANE_ID).waiting, false, 'two seconds after the detail: draw as today');
  assert.equal(emits(), before + 1, 'the deadline is announced once');
  sent(io.slices(), 0).resolve(sliced()); await settle();
  assert.equal(sliceState(reads, LANE_ID).status, 'held', 'the late answer for the current pair is applied');
  assert.equal(emits(), before + 2, 'and announced once');
  assert.equal(io.slices().length, 1);
});

test('a changed pair while a read is out drops the old completion and reads again', async t => {
  const { io, reads } = setup(t);
  reads.updateInventory(inventory(lane(REV_A, 1)));
  askSlices(reads, LANE_ID);
  reads.updateInventory(inventory(lane(REV_A, 2)));
  assert.equal(io.slices().length, 2, 'a new version reads again');
  sent(io.slices(), 0).resolve(sliced({ g1: 'sl-pears' })); await settle();
  assert.equal(sliceState(reads, LANE_ID).status, 'loading', 'the answer for the older pair is dropped');
  assert.equal(sliceState(reads, LANE_ID).slices, null);
  sent(io.slices(), 1).resolve(sliced({}, REV_A, 2)); await settle();
  assert.equal(sliceState(reads, LANE_ID).slices.links.size, 0);
});

test('a goal that leaves the lane and comes back at a constant version is read again at every pair, also the earlier one', async t => {
  const { io, reads } = setup(t);
  reads.updateInventory(inventory(lane(REV_A, 4)));
  askSlices(reads, LANE_ID);
  sent(io.slices(), 0).resolve(sliced({ g1: 'sl-pears' }, REV_A, 4)); await settle();
  assert.equal(sliceState(reads, LANE_ID).slices.links.get('g1'), 'sl-pears');
  reads.updateInventory(inventory(lane(REV_B, 4)));
  assert.equal(io.slices().length, 2, 'the goal left: a new revision at the same version reads again');
  assert.equal(sliceState(reads, LANE_ID).slices, null, 'the answer of the older pair is not offered for the new one');
  sent(io.slices(), 1).resolve(sliced({}, REV_B, 4)); await settle();
  reads.updateInventory(inventory(lane(REV_A, 4)));
  assert.equal(io.slices().length, 3, 'the pair returned to an earlier value: read again, never the first answer');
  sent(io.slices(), 2).resolve(sliced({}, REV_A, 4)); await settle();
  assert.equal(sliceState(reads, LANE_ID).slices.links.has('g1'), false, 'the returned goal is in no slice');
});

test('a refusal, a failure and a reply without the fields draw as today and are not asked again for the same pair', async t => {
  for (const [label, answer] of [
    ['refusal', call => call.resolve({ type: 'work_lanes.show.error', error_code: 'work_lane_slice_read_invalid' })],
    ['rejected refusal', call => call.reject({ error_code: 'work_lane_slice_read_invalid' })],
    ['failure', call => call.reject(new Error('timed out'))],
    ['older service', call => call.resolve(detail())],
    ['another lane', call => call.resolve({ ...sliced(), lane: { lane_id: 'lane_meadow' }, projection: { lane_id: 'lane_meadow' } })],
  ]) {
    await t.test(label, async t2 => {
      const { io, reads } = setup(t2);
      reads.updateInventory(inventory(lane()));
      askSlices(reads, LANE_ID);
      answer(sent(io.slices(), 0)); await settle();
      const state = sliceState(reads, LANE_ID);
      assert.equal(state.slices, null);
      assert.equal(state.waiting, false, 'nothing waits on a settled read');
      askSlices(reads, LANE_ID);
      reads.updateInventory(inventory({ ...lane(), title: 'Presence only' }));
      assert.equal(io.slices().length, 1, 'no repeat until the next named read');
      reads.updateInventory(inventory(lane(REV_C)));
      assert.equal(io.slices().length, 2, 'a new pair is the next read');
    });
  }
});

test('after a reconnect the slices are read again, also at the same pair', async t => {
  const { io, reads } = setup(t);
  reads.updateInventory(inventory(lane()));
  askSlices(reads, LANE_ID);
  sent(io.slices(), 0).resolve(sliced()); await settle();
  lost(reads);
  assert.equal(io.slices().length, 1, 'nothing is read while disconnected');
  reads.updateInventory(inventory(lane()));
  assert.equal(io.slices().length, 2, 'the reconnect snapshot reads them again');
  sent(io.slices(), 1).resolve(sliced({ g2: 'sl-pears' })); await settle();
  assert.equal(sliceState(reads, LANE_ID).slices.links.get('g2'), 'sl-pears');
});

test('an answer out when the connection drops is dropped', async t => {
  const { io, reads } = setup(t);
  reads.updateInventory(inventory(lane()));
  askSlices(reads, LANE_ID);
  lost(reads);
  sent(io.slices(), 0).resolve(sliced()); await settle();
  assert.notEqual(sliceState(reads, LANE_ID).status, 'held');
  reads.updateInventory(inventory(lane()));
  assert.equal(io.slices().length, 2);
});

test('the answer is dropped when the lane leaves the inventory', async t => {
  const { io, reads } = setup(t);
  reads.updateInventory(inventory(lane()));
  askSlices(reads, LANE_ID);
  sent(io.slices(), 0).resolve(sliced()); await settle();
  reads.updateInventory(inventory(null));
  assert.deepEqual(sliceState(reads, LANE_ID), { status: 'idle', slices: null, waiting: false });
  reads.updateInventory(inventory(lane()));
  assert.equal(io.slices().length, 1, 'a lane that comes back is read when its page asks again');
});

test('a change-only refresh of the detail carries no slices and the slices answer never passes through it', async t => {
  const { io, reads } = setup(t);
  const base = { ...detail(REV_A, 1), cursor: 'cursor_a', events: [], events_total: 0, updates: [], work_index: { available: true }, explicit_member_positions: {} };
  reads.updateInventory(inventory(lane(REV_A, 1)));
  void reads.requestMembers(LANE_ID); askSlices(reads, LANE_ID);
  sent(io.details(), 0).resolve(base); sent(io.slices(), 0).resolve(sliced()); await settle();
  reads.updateInventory(inventory(lane(REV_B, 2)));
  const refresh = sent(io.details(), 1);
  assert.equal(refresh.options.changedAfter, 'cursor_a', 'the detail refresh is change-only');
  assert.equal(refresh.options.withSlices, undefined, 'and never asks for slices');
  assert.deepEqual(sent(io.slices(), 1).options, { membersLimit: 1, withSlices: true }, 'the slices read again on its own');
  refresh.resolve({ type: 'work_lanes.show.delta', lane_id: LANE_ID, base_cursor: 'cursor_a', cursor: 'cursor_b', detail_revision: REV_B,
    lane: { lane_id: LANE_ID, version: 2 }, projection: { lane_id: LANE_ID, goals: [], goals_total: 0 }, member_ids: [], members: [], live: {},
    events: [], events_total: 0, updates: [], work_index: { available: true }, explicit_member_positions: {} });
  sent(io.slices(), 1).resolve(sliced({ g3: 'sl-pears' }, REV_B, 2)); await settle();
  const held = reads.getRead(LANE_ID, 'members').reply;
  assert.equal(held.detail_revision, REV_B, 'the delta was merged');
  assert.equal(Object.hasOwn(held, 'slices') || Object.hasOwn(held, 'slice_links'), false, 'the detail holds no slices');
  assert.equal(sliceState(reads, LANE_ID).slices.links.get('g3'), 'sl-pears');
});

test('the wait ends when its timer fires, even when the clock still reads a millisecond before the deadline', async t => {
  const { io, reads, timersOnly, clockOnly, emits } = setup(t);
  reads.updateInventory(inventory(lane()));
  void reads.requestMembers(LANE_ID); askSlices(reads, LANE_ID);
  sent(io.details(), 0).resolve(detail()); await settle();
  const before = emits();
  clockOnly(1999);
  timersOnly(2000);
  assert.equal(sliceState(reads, LANE_ID).waiting, false, 'the timer fired: no more waiting, whatever now() says');
  assert.equal(emits(), before + 1, 'and the page is told');
});

test('after a disconnect a held answer stays offered, nothing is asked or waited for, and the next inventory reads again', async t => {
  const { io, reads } = setup(t);
  reads.updateInventory(inventory(lane()));
  askSlices(reads, LANE_ID);
  sent(io.slices(), 0).resolve(sliced()); await settle();
  lost(reads);
  const state = sliceState(reads, LANE_ID);
  assert.equal(state.status, 'held', 'the held answer stays with the held detail');
  assert.equal(state.slices.links.get('g1'), 'sl-pears');
  assert.equal(state.waiting, false);
  askSlices(reads, LANE_ID);
  assert.equal(io.slices().length, 1, 'nothing is asked on the lost connection');
  reads.updateInventory(inventory(lane()));
  assert.equal(io.slices().length, 2, 'the next inventory reads again');
  assert.equal(sliceState(reads, LANE_ID).status, 'loading');
});

test('a read out when the connection drops offers nothing and does not wait while disconnected', async t => {
  const { io, reads } = setup(t);
  reads.updateInventory(inventory(lane()));
  void reads.requestMembers(LANE_ID); askSlices(reads, LANE_ID);
  sent(io.details(), 0).resolve(detail()); await settle();
  assert.equal(sliceState(reads, LANE_ID).waiting, true);
  lost(reads);
  assert.deepEqual(sliceState(reads, LANE_ID), { status: 'stale', slices: null, waiting: false });
});

test('R1: a reply of another pair is no answer: the read stays open, nothing is asked again, the next pair reads again', async t => {
  for (const [label, reply] of [
    ['a newer revision', sliced({ g1: 'sl-pears' }, REV_B, 1)],
    ['an older version', sliced({ g1: 'sl-pears' }, REV_A, 0)],
    ['a newer version', sliced({ g1: 'sl-pears' }, REV_A, 2)],
  ]) {
    await t.test(label, async t2 => {
      const { io, reads, tick } = setup(t2);
      reads.updateInventory(inventory(lane(REV_A, 1)));
      void reads.requestMembers(LANE_ID); askSlices(reads, LANE_ID);
      sent(io.details(), 0).resolve(detail(REV_A, 1)); await settle();
      sent(io.slices(), 0).resolve(reply); await settle();
      const state = sliceState(reads, LANE_ID);
      assert.equal(state.status, 'loading', 'not held, not failed: the read for the asked pair stays open');
      assert.equal(state.slices, null);
      assert.equal(state.waiting, true, 'a first draw still waits inside its two seconds');
      tick(2000);
      assert.equal(sliceState(reads, LANE_ID).waiting, false, 'and no longer');
      askSlices(reads, LANE_ID);
      reads.updateInventory(inventory({ ...lane(REV_A, 1), title: 'Presence only' }));
      assert.equal(io.slices().length, 1, 'nothing is asked twice for one pair');
      reads.updateInventory(inventory(lane(REV_B, 2)));
      assert.equal(io.slices().length, 2, 'the next pair reads again');
      sent(io.slices(), 1).resolve(sliced({ g2: 'sl-pears' }, REV_B, 2)); await settle();
      assert.equal(sliceState(reads, LANE_ID).slices.links.get('g2'), 'sl-pears');
    });
  }
});

test('R1: a reply without a version is matched by its revision alone, as the detail reads do', async t => {
  const { io, reads } = setup(t);
  reads.updateInventory(inventory(lane(REV_A, 1)));
  askSlices(reads, LANE_ID);
  const reply = sliced();
  delete reply.lane.version;
  sent(io.slices(), 0).resolve(reply); await settle();
  assert.equal(sliceState(reads, LANE_ID).status, 'held');
});
