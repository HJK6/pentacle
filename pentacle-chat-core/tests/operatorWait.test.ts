import assert from 'node:assert/strict';
import test from 'node:test';
import {
  readableCardGoals, readableLeadGoals, readableRoad,
} from '../src/services/readableLanes';
import { normalizeWorkLanesInventory } from '../src/services/workLanes';

const parkedAt = '2026-12-03';
const parking = { at: parkedAt, reason: 'Resume after the review' };
const id = (rank: number) => 'g_' + rank.toString(16).padStart(24, '0');
const goal = (rank: number, extra = {}) => ({
  goal_id: id(rank), title: 'Goal ' + rank, rank, state: 'not_started',
  done: 0, total: 1, moving: 0, blocked: 0, working: false, ...extra,
});

function lane(goals: ReturnType<typeof goal>[], fields = {}) {
  const result = normalizeWorkLanesInventory({
    lanes: [{ lane_id: 'workspace', title: 'Workspace', state: 'active', goals, goals_total: goals.length, ...fields }],
  });
  assert.ok(result?.lanes[0]);
  const normalized = result.lanes[0];
  return {
    ...normalized, goal_road: normalized.goal_road ?? undefined,
    goal_classes: normalized.goal_classes ?? undefined, goal_counts: undefined,
    default_goal: normalized.default_goal ?? undefined,
  };
}

test('goal parking decodes a real date and a complete reason', () => {
  const parked = lane([goal(0, { parked_at: parkedAt }), goal(1)], {
    selected_goal: goal(0, { parked: parking, summary_line: 'Existing detail' }),
  });
  assert.equal(parked.goals?.[0]?.parked_at, parkedAt);
  assert.equal(Object.hasOwn(parked.goals?.[1] ?? {}, 'parked_at'), false);
  assert.deepEqual(parked.selected_goal?.parked, parking);
  assert.equal(parked.selected_goal?.summary_line, 'Existing detail');

  for (const invalid of [
    { at: '2026-02-30', reason: 'Invalid day' },
    { at: parkedAt, reason: '' },
    { at: parkedAt, reason: 'two\nlines' },
    { at: parkedAt, reason: 'x'.repeat(281) },
    { at: parkedAt },
  ]) {
    const decoded = lane([goal(0, { parked_at: '2026-02-30' })], {
      selected_goal: goal(0, { parked: invalid }),
    });
    assert.equal(Object.hasOwn(decoded.goals?.[0] ?? {}, 'parked_at'), false);
    assert.equal(Object.hasOwn(decoded.selected_goal ?? {}, 'parked'), false);
  }
});

test('a 65-goal road without positions keeps sent order, with the default last', () => {
  const goals = [...Array.from({ length: 64 }, (_, index) => goal(index + 1)), goal(0, { parked_at: parkedAt })];
  const item = lane(goals, { default_goal: { state: 'not_started', done: 0, total: 1 } });
  assert.deepEqual(readableRoad(item).map(stop => stop.goal.goal_id), [...goals.map(row => row.goal_id), null]);
});

test('the road uses positions when sent and each class stays with its own goal', () => {
  const item = lane([goal(0, { pos: 2 }), goal(2, { pos: 0 }), goal(1, { pos: 1 })], {
    goal_classes: 'qwb-', goal_road: 'wbq',
  });
  assert.deepEqual(readableRoad(item).map(stop => [stop.goal.goal_id, stop.goalClass]), [
    [id(2), 'working'], [id(1), 'blocked'], [id(0), 'queued'],
  ]);
});

test('mobile lead and home picks follow sent order within their activity groups', () => {
  const parked = goal(0, { parked_at: parkedAt });
  const groups = (classes: string) => lane([goal(1), goal(2), parked], { goal_classes: classes + '-' });
  assert.deepEqual(readableLeadGoals(groups('www')).map(stop => stop.goal.goal_id), [id(1), id(2)]);
  assert.deepEqual(readableLeadGoals(groups('mww')).map(stop => stop.goal.goal_id), [id(2), id(0)]);
  assert.deepEqual(readableLeadGoals(groups('wwq')).map(stop => stop.goal.goal_id), [id(1), id(2)]);
  assert.deepEqual(readableCardGoals(groups('mbw')).map(stop => stop.goal.goal_id), [id(1), id(2)]);
  assert.deepEqual(readableCardGoals(lane([goal(1), parked], { goal_classes: 'qq-' })).map(stop => stop.goal.goal_id), [id(1)]);
  assert.deepEqual(readableCardGoals(lane([parked], { goal_classes: 'q-' })).map(stop => stop.goal.goal_id), [id(0)]);
});
