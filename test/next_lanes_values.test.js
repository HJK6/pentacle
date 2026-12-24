'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { readableItemKind, readableItemStage: sharedStage } = require('../pentacle-chat-core/src/services/readableLanes.ts');
const { readableItemStage } = require('../pentacle-chat-core/src/services/webLaneStatus.ts');

// D54: a blocked item with a valid wait and an attached lead reads Waiting on Web as on the phone, in stage and kind.
test('a valid wait wins over an attached lead in the Web item stage, as in the shared rules', () => {
  const member = { spec_id: 'spec_wait', status: 'blocked', lead_seat: {}, seats: [{ activity: 'idle' }],
    expected_wait: { state: 'waiting', until: '2027-01-08T09:00:00Z', reason: 'Thirty days of data.', by: null, registered_at: null } };
  assert.equal(readableItemStage(member), 'Waiting');
  assert.equal(readableItemStage(member), sharedStage(member));
  assert.equal(readableItemKind(member), 'waiting');
  // Without the wait the lead still reads In progress.
  assert.equal(readableItemStage({ ...member, expected_wait: null }), 'In progress');
  assert.equal(readableItemStage({ ...member, expected_wait: { ...member.expected_wait, state: 'due' } }), 'In progress');
});

// The phone's laneValues cases (pentacle-mobile tests/components/lanes/laneValues.test.ts at 485ba439), with the same
// expected strings. Days are read in the viewer's zone, so every instant is built from local clock values.
const values = require('../renderer/next/lanes_values');
const { cardLeadGoals, dayWord, finishedFacts, goalDay, goalFacts, goalHours, goalMeta, goalSegments, laneCounts, laneHours, laneSegments } = values;

const local = (month, day, hour, minute = 0, year = 2026) => new Date(year, month - 1, day, hour, minute).toISOString();
const NOW = Date.parse(local(12, 18, 9)); // Friday Dec 18, 9:00 for the viewer
const lane = over => ({ lane_id: 'wl-1', title: 'Bridge', state: 'active', ...over });
const stop = (goal, goalClass) => ({ goal: { goal_id: 'g_1', title: 'Goal', rank: 1, state: 'in_progress', done: 0, total: 1, ...goal }, goalClass, isDefault: false, number: 1, position: null });
const member = over => ({ spec_id: 'spec_x', status: 'in_progress', ...over });
const worked = (active_h, censored = false) => ({ elapsed_h: 9, censored, active_h, seats: 1, qa_rounds: 0, as_of: '' });

test('goal bar: blocked leaves out waiting, never below zero; empty goals have no stretch', () => {
  for (const wait_projection_version of [2, 3]) {
    assert.equal(goalSegments({ state: 'in_progress', done: 0, total: 2, blocked: 1, waiting: 1, wait_projection_version }).blocked, 1);
  }
  assert.deepEqual(goalSegments({ state: 'in_progress', done: 2, total: 8, moving: 3, blocked: 2, waiting: 1 }), { done: 2, moving: 3, blocked: 1, total: 8 });
  assert.deepEqual(goalSegments({ state: 'in_progress', done: 0, total: 4, moving: 0, blocked: 1, waiting: 3 }), { done: 0, moving: 0, blocked: 0, total: 4 });
  assert.deepEqual(goalSegments({ state: 'in_progress', done: 0, total: 0 }), { done: 0, moving: 0, blocked: 0, total: 0 });
});

test('lane bar counts named goals by class from the road, and leaves the unplaced goal out of the four counts', () => {
  assert.deepEqual(laneSegments(lane({ goal_road: 'dwmbqd', goals_total: 6 })), { done: 2, moving: 2, blocked: 1, total: 6 });
  assert.deepEqual(laneSegments(lane({ goal_counts: [2, 1, 1, 3], goal_classes: 'wd-' })), { done: 3, moving: 2, blocked: 1, total: 7 });
  assert.deepEqual(laneSegments(lane({ goal_counts: [2, 1, 1, 3], goal_classes: 'wdm' })), { done: 3, moving: 1, blocked: 1, total: 6 });
  assert.deepEqual(laneSegments(lane({ goal_counts: [0, 0, 1, 0], goal_classes: 'qx', goal_waiting: 2 })), { done: 0, moving: 0, blocked: 0, total: 2 });
  assert.deepEqual(laneSegments(lane({ goal_counts: [0, 0, 0, 0], goal_classes: 'b' })), { done: 0, moving: 0, blocked: 0, total: 0 });
  assert.equal(laneSegments(lane({})), null);
  // The Web normalizer's shape: counts as an object with the view's waiting count, and a null road.
  assert.deepEqual(laneSegments(lane({ goal_road: null, goal_counts: { moving: 2, blocked: 1, queued: 1, done: 3 }, goal_classes: 'wd-' })), { done: 3, moving: 2, blocked: 1, total: 7 });
  assert.deepEqual(laneSegments(lane({ goal_road: null, goal_counts: { moving: 0, blocked: 0, queued: 1, done: 0, waiting: 2 }, goal_classes: 'qx' })), { done: 0, moving: 0, blocked: 0, total: 2 });
  assert.equal(laneSegments(lane({ goal_road: null, goal_counts: null })), null);
});

test('lane hours: complete, partial and missing estimates', () => {
  assert.equal(laneHours(lane({ open_estimate_h: { p25: 50, median: 74.4, p75: 90 }, estimate_complete: true })), '~74h left');
  assert.equal(laneHours(lane({ open_estimate_h: { p25: 20, median: 30, p75: 40 }, estimate_complete: false })), '~30h+ left');
  assert.equal(laneHours(lane({ open_estimate_h: null })), 'no estimate');
  assert.equal(laneHours(lane({})), 'no estimate');
  // Web keeps the estimate under the lane's progress.
  assert.equal(laneHours(lane({ progress: { open_estimate_h: { p25: 20, median: 30, p75: 40 }, estimate_complete: false } })), '~30h+ left');
  assert.equal(laneHours(lane({ progress: { open_estimate_h: { p25: 0.2, median: 0.4, p75: 0.9 }, estimate_complete: true } })), '<1h left');
  assert.equal(laneHours(lane({ progress: { open_estimate_h: null, estimate_complete: null } })), 'no estimate');
});

test('goal hours: left_h, no estimate with open items, nothing when finished or empty', () => {
  assert.equal(goalHours({ done: 5, total: 8, left_h: 6.2 }), '~6h left');
  assert.equal(goalHours({ done: 5, total: 8, left_h: null }), 'no estimate');
  assert.equal(goalHours({ done: 8, total: 8, left_h: null }), null);
  assert.equal(goalHours({ done: 0, total: 0, left_h: null }), null);
});

test('goal day: a waiting goal shows its wait date, others their ETA, null shows nothing', () => {
  assert.equal(goalDay(stop({ wait: { items: 1, next_check: local(1, 8, 9, 0, 2027) }, eta_at: local(12, 18, 14) }, 'waiting'), NOW), 'Jan 8');
  assert.equal(goalDay(stop({ eta_at: local(12, 18, 14) }, 'working'), NOW), 'Today');
  assert.equal(goalDay(stop({ eta_at: local(12, 22, 14) }, 'moving'), NOW), 'Tue');
  assert.equal(goalDay(stop({ eta_at: null }, 'working'), NOW), null);
  assert.equal(dayWord(local(12, 18, 23, 30), NOW), 'Today');
  assert.equal(dayWord(local(12, 19, 0, 30), NOW), 'Sat');
});

test('lead goals on a card come from previews alone: a parked or finished goal is never one', () => {
  const goals = parked => [
    { goal_id: 'g_1', title: 'Shipped', rank: 1, state: 'done', done: 2, total: 2 },
    { goal_id: 'g_2', title: 'Held', rank: 2, state: 'in_progress', done: 0, total: 3, ...(parked ? { parked_at: '2026-12-01' } : {}) },
  ];
  assert.deepEqual(cardLeadGoals(lane({ goals: goals(true), goal_classes: 'dm-' })), []);
  assert.deepEqual(cardLeadGoals(lane({ goals: goals(false), goal_classes: 'dm-' })).map(s => s.goal.title), ['Held']);
  const many = ['w', 'm', 'b'].map((_, i) => ({ goal_id: `g_${i}`, title: `G${i}`, rank: i, state: 'in_progress', done: 0, total: 1 }));
  assert.deepEqual(cardLeadGoals(lane({ goals: many, goal_classes: 'wmb-' })).map(s => s.goal.title), ['G0', 'G1']);
});

test('lane counts line: working, blocked, waiting and goals without an estimate', () => {
  const road = [stop({ left_h: 2 }, 'working'), stop({ left_h: null }, 'working'), stop({ left_h: 3 }, 'blocked'),
    stop({ left_h: 1 }, 'waiting'), stop({ left_h: null }, 'done'), stop({ left_h: null, parked_at: '2026-12-01' }, 'queued')];
  assert.equal(laneCounts(road), '2 working · 1 blocked · 1 waiting · 1 not estimated');
  assert.equal(laneCounts([]), '');
});

test('goal meta: earliest start, worked hours with + when any is missing or censored, and the range only with left_h', () => {
  const members = [
    member({ spec_id: 'a', transitions: [{ status: 'in_progress', at: '2026-12-14' }], worked: worked(4.1), estimate: { p25: 1, median: 2, p75: 4 } }),
    member({ spec_id: 'b', transitions: [{ status: 'in_progress', at: '2026-12-13' }], worked: worked(5.3), estimate: { p25: 3, median: 4, p75: 5 } }),
    member({ spec_id: 'c', status: 'completed', worked: { ...worked(0.5), elapsed_h: 1 }, estimate: { p25: 9, median: 9, p75: 9 } }),
  ];
  assert.equal(goalMeta(members, 6), 'Started Dec 13 · 9.9h worked · left 4–9h');
  assert.equal(goalMeta(members, null), 'Started Dec 13 · 9.9h worked');
  const censored = [...members, member({ spec_id: 'd', worked: { ...worked(7, true), elapsed_h: 1 } })];
  assert.equal(goalMeta(censored, null), 'Started Dec 13 · 9.9h+ worked');
  assert.equal(goalMeta([member({ spec_id: 'e' })], null), '');
});

test('goal facts in the originals order, each hidden without a value', () => {
  const members = [
    member({ spec_id: 'w', status: 'blocked', expected_wait: { state: 'waiting', until: local(1, 8, 9, 0, 2027), reason: 'The comparison needs thirty days of data.', by: null, registered_at: null } }),
    member({ spec_id: 'b', status: 'blocked', blocked_line: 'The new web release.' }),
    member({ spec_id: 'p', status: 'in_progress', next_line: 'Ship the review screens.' }),
    member({ spec_id: 'k', status: 'in_progress', seats: [{ stream_id: 's', activity: 'working' }], next_line: 'Run the two-task test.' }),
  ];
  assert.deepEqual(goalFacts(members, 'You can answer on your phone.'), [
    { key: 'blocked', name: 'Blocked on', text: 'The new web release.' },
    { key: 'waiting', name: 'Waiting', text: 'Until Jan 8. The comparison needs thirty days of data.' },
    { key: 'when', name: 'Done when', text: 'You can answer on your phone.' },
    { key: 'next', name: 'Next', text: 'Run the two-task test.' },
  ]);
  assert.deepEqual(goalFacts([members[2]], null), [{ key: 'next', name: 'Next', text: 'Ship the review screens.' }]);
  const held = [member({ spec_id: 'x', status: 'blocked', blocked_line: 'The new web release.' }), member({ spec_id: 'y', status: 'blocked', next_line: 'Ship the review screens.' }),
    member({ spec_id: 'z', status: 'ready_for_dev', next_line: 'Queued next.' }), member({ spec_id: 'c', status: 'completed', next_line: 'Already shipped.' })];
  assert.equal(goalFacts(held, null).find(f => f.key === 'next')?.text, 'Ship the review screens.');
  assert.deepEqual(goalFacts([held[0], held[3]], null).map(f => f.key), ['blocked']);
  assert.deepEqual(goalFacts([], null), []);
});

test('calendar-date transitions keep their own day west of UTC', () => {
  assert.equal(finishedFacts(member({ status: 'completed', transitions: [{ status: 'completed', at: '2026-12-17' }] })), 'Dec 17');
  assert.equal(goalMeta([member({ transitions: [{ status: 'in_progress', at: '2026-12-14' }] }), member({ spec_id: 'b', transitions: [{ status: 'in_progress', at: '2026-12-15' }] })], null), 'Started Dec 14');
  assert.equal(finishedFacts(member({ status: 'completed', transitions: [{ status: 'completed', at: local(12, 17, 21) }] })), 'Dec 17');
});

test('finished item: completion date and hours taken, each omitted when missing or censored', () => {
  const done = w => member({ status: 'completed', transitions: [{ status: 'completed', at: '2026-12-15' }], worked: w });
  assert.equal(finishedFacts(done({ ...worked(2.8), elapsed_h: 3 })), 'Dec 15 · 2.8h');
  assert.equal(finishedFacts(done({ ...worked(2.8, true), elapsed_h: 3 })), 'Dec 15');
  assert.equal(finishedFacts(member({ status: 'completed' })), null);
});
