import assert from 'node:assert/strict';
import test from 'node:test';
import { normalizeWorkLanesInventory, parseWorkLaneUpdatesRequest, parseWorkLaneUpdatesReply,
  workLaneUpdateMark, type WorkLaneFeedKind } from '../src/services/workLanes.ts';

const goal_id = 'g_' + 'a'.repeat(24);
const lane_id = 'wl-fixture';
const type = 'work_lanes.updates';
const seen = type + '.seen';
const marks: Record<WorkLaneFeedKind, string> = {
  item_done: 'done', item_unblocked: 'done', item_blocked: 'blocked', item_waiting: 'waiting',
  milestone: 'done', lane_started: 'done', lane_completed: 'done', lane_unblocked: 'done',
  lane_blocked: 'blocked', major_decision: 'decision',
};
const rows = Object.keys(marks).map((kind, i) => ({
  seq: 10 - i, update_id: 'update-' + i, kind, lane_id, lane_title: 'Bridge',
  goal_id: i === 4 ? null : goal_id, goal_title: i === 4 || i === 1 ? null : 'Reach the far bank',
  spec_id: i < 4 ? 'spec_demo__bridge' : null, text: i === 4 ? '😀'.repeat(280) : 'Steel arrived.',
  ts: '2027-01-01T00:00:00Z', until: i === 3 ? '2027-01-15' : null, seen_mark: i === 9 ? 1 : null,
}));

test('wire visits retain all row kinds, absent and removed goals, empty pages and both error replies', () => {
  const page = { type: type + '.ok', head: 10, new_total: 9, next: null, rows };
  assert.deepEqual(parseWorkLaneUpdatesReply(page), page);
  for (const row of rows) assert.equal(workLaneUpdateMark(row.kind as WorkLaneFeedKind), marks[row.kind as WorkLaneFeedKind]);
  for (const reply of [
    { ...page, head: 0, new_total: 0, rows: [] },
    { type: seen + '.ok', mark: 2, marked: 0 },
    { type: type + '.error', error_code: 'work_lanes_invalid' },
    { type: seen + '.error', error_code: 'work_lanes_unauthorized' },
  ]) assert.deepEqual(parseWorkLaneUpdatesReply(reply), reply);
  for (const request of [
    { type, lane_id, goal_id, kinds: ['item_done'], before: 10, limit: 30 },
    { type: seen, scope: 'all', through: 10 }, { type: seen, update_ids: ['update-2'] },
  ]) assert.deepEqual(parseWorkLaneUpdatesRequest(request), request);
  assert.equal(parseWorkLaneUpdatesRequest({ type, goal_id }), null);
  assert.equal(parseWorkLaneUpdatesRequest({ type: seen, scope: 'all', through: 1, update_ids: ['x'] }), null);
  assert.equal(parseWorkLaneUpdatesReply({ ...page, rows: [{ ...rows[0], seen_mark: -1 }] }), null);
});

test('inventory and show retain feed fields and distinguish parked previews by date alone', () => {
  const fields = { latest_update: rows[0], updates_new: 9 };
  const goal = { goal_id, title: 'Bridge', state: 'in_progress', rank: 1, total: 2, done: 0,
    left_h: null, moving: 1, blocked: 1, waiting: 1, eta_at: '2027-01-02T00:00:00Z' };
  const session = (extra: object) => normalizeWorkLanesInventory({ ...fields, lanes: [
    { ...fields, lane_id, state: 'paused', goals: [{ ...goal, ...extra }] },
  ] })!;
  const inventory = session({});
  for (const entry of [inventory, inventory.lanes[0]]) {
    assert.deepEqual(entry.latest_update, rows[0]);
    assert.equal(entry.updates_new, 9);
  }
  for (const extra of [{}, { parked_at: '2027-01-01' }, { done_when: 'Done when traffic flows.', latest_update: rows[1] }]) {
    assert.deepEqual(session(extra).lanes[0].goals, [{ ...goal, ...extra }]);
  }
});
