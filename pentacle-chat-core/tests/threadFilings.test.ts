import test from 'node:test';
import assert from 'node:assert/strict';
import { THREAD_FACT_LABELS, decodeThreadFilings, placeThreadFilings, threadFilingLabel, threadFilingTarget } from '../src/index';

const item = (kind: 'spec' | 'goal' | 'lane', extra = {}) => ({ kind, id: `${kind}-1`, name: `A ${kind}`, created: false, ...extra });
const card = (order: number, minute: number) => ({ saved_at: `2026-12-24T12:${String(minute).padStart(2, '0')}:00+00:00`, order, items: [item('lane')] });

test('each kind has a created and an updated label in the one map', () => {
  assert.deepEqual((['spec', 'goal', 'lane'] as const).flatMap(kind => [true, false].map(created => threadFilingLabel({ kind, created }))),
    ['Spec created', 'Spec updated', 'Goal created', 'Goal updated', 'Lane created', 'Lane updated']);
  assert.equal(Object.keys(THREAD_FACT_LABELS).length, 10);
});

test('an unreadable card or item is left out and the rest stay', () => {
  const good = item('spec', { lane_id: 'lane-1', goal_id: 'g_1', epic_id: 'epic_1', points: [1] });
  assert.deepEqual(decodeThreadFilings(undefined), []);
  assert.deepEqual(decodeThreadFilings('x'), []);
  assert.deepEqual(decodeThreadFilings([
    { ...card(3, 1), items: [good, { ...good, kind: 'rule' }, { ...good, name: '' }, { ...good, lane_id: 4 }, null] },
    { ...card(4, 1), items: [] }, { ...card(5, 1), saved_at: 'never' }, { ...card(6, 1), order: '6' }, 7,
  ]), [{ saved_at: card(3, 1).saved_at, order: 3, items: [good] }]);
});

test('a lane opens by its id, a spec and a goal only through a lane', () => {
  assert.deepEqual(threadFilingTarget(item('lane')), { laneId: 'lane-1' });
  assert.deepEqual(threadFilingTarget(item('spec', { lane_id: 'l', goal_id: 'g' })), { laneId: 'l', goalId: 'g', specId: 'spec-1' });
  assert.deepEqual(threadFilingTarget(item('spec', { lane_id: 'l' })), { laneId: 'l', specId: 'spec-1' });
  assert.deepEqual(threadFilingTarget(item('goal', { lane_id: 'l', goal_id: 'g' })), { laneId: 'l', goalId: 'g' });
  assert.equal(threadFilingTarget(item('spec')), null);
  assert.equal(threadFilingTarget(item('goal', { goal_id: 'g' })), null);
});

test('a card follows the last message at or before its time, two by time and then order', () => {
  const times = ['2026-12-24T12:10:00Z', null, '2026-12-24T12:20:00Z'];
  const orders = (placed: Map<number, { order: number }[]>) => [...placed].map(([after, cards]) => [after, cards.map(c => c.order)]);
  assert.deepEqual(orders(placeThreadFilings([card(4, 40), card(2, 20), card(9, 15), card(3, 40), card(1, 10)], times, false)),
    [[0, [1, 9]], [2, [2, 3, 4]]]);
  assert.deepEqual(orders(placeThreadFilings([card(1, 5)], times, false)), []);
  assert.deepEqual(orders(placeThreadFilings([card(1, 5)], times, true)), [[-1, [1]]]);
  assert.deepEqual(orders(placeThreadFilings([card(1, 5)], [null], true)), []);
});
