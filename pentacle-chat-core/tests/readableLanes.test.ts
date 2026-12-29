import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { readableAge, readableByActivity, readableGoalClass, readableLastActivity, readableMapLanes, readableHours, readableLaneClass, readableLeadGoals, readableSeatCount, readableSentence, readableTrouble } from '../src/services/readableLanes';
import type { LaneViewChecks, LaneViewLane as WorkLane, LaneViewMember as WorkLaneMember, LaneViewSeat as WorkLaneSeat } from '../src/types/laneViewTypes';
import type { LaneClass } from '../src/services/readableLanes';

const goal = { state: 'in_progress' as const, done: 0, total: 2 };
const lane = (extra: Partial<WorkLane> = {}) => ({ state: 'active', title: 'Lane', goals: [], ...extra } as WorkLane);
const seat = (activity: WorkLaneSeat['activity']) => ({ stream_id: 's', role: null, host: null, visibility: null, activity, last_activity: null });

test('goal classes prefer the inventory letter and otherwise derive detail or legacy state', () => {
  assert.equal(readableGoalClass(goal, 'b'), 'blocked');
  assert.equal(readableGoalClass({ ...goal, total: 0, done: 0, moving: 0, blocked: 0, working: false }), 'queued');
  assert.equal(readableGoalClass({ ...goal, done: 2, working: true }), 'done');
  assert.equal(readableGoalClass({ ...goal, moving: 1, blocked: 0, working: true }), 'working');
  assert.equal(readableGoalClass({ ...goal, moving: 1, blocked: 0, working: false }), 'moving');
  assert.equal(readableGoalClass({ ...goal, moving: 0, blocked: 1, working: false }), 'blocked');
  assert.equal(readableGoalClass(goal), 'moving');
  assert.equal(readableGoalClass({ ...goal, moving: 0, blocked: 1, working: false }, undefined, true), 'moving');
});
test('lane classes use uncapped counts and lead goals use class letters and sent order', () => {
  const goals = Array.from({ length: 8 }, (_, rank) => ({ ...goal, goal_id: `${rank}`, title: `${rank}`, rank }));
  const item = lane({ goals, goal_counts: [1, 9, 2, 0], goal_classes: 'bbbbbbbm-' });
  assert.equal(readableLaneClass(item), 'moving');
  assert.deepEqual(readableLeadGoals(item).map(x => x.goal.goal_id), ['7']);
  assert.equal(readableLaneClass(lane({ goal_counts: [0, 1, 0, 0], goal_classes: '-' })), 'idle');
  assert.equal(readableLaneClass(lane({ goal_counts: [0, 0, 3, 1], goal_classes: '-' })), 'idle');
  assert.equal(readableLaneClass(lane({ state: 'paused', goal_counts: [1, 0, 0, 0] })), 'paused');
});
test('age and hours floor and round without inventing missing values', () => {
  const now = Date.parse('2026-11-10T12:00:00Z');
  assert.equal(readableAge(null, now), null);
  assert.equal(readableAge('invalid', now), null);
  assert.equal(readableAge('2026-11-10T11:59:30Z', now), 'now');
  assert.equal(readableAge('2026-11-09T12:00:00Z', now), '1d');
  assert.equal(readableHours(.9), '<1h left');
  assert.equal(readableHours(1.5), '~2h left');
  assert.equal(readableHours(null), null);
});
test('sentences and seat counts respect missing data and truncated lists', () => {
  const member: WorkLaneMember = { spec_id: 'a', status: 'blocked', status_line: 'Working', blocked_line: 'approval', open_questions: { count: 1, first_question_id: null } };
  assert.equal(readableSentence(member), 'approval');
  assert.equal(readableSentence({ ...member, blocked_line: null }), null);
  assert.equal(readableSentence({ ...member, status: 'in_progress' }), 'Waiting on your answer.');
  assert.equal(readableSeatCount({ ...member, seats: [seat('working')], seats_total: 2 }), '1+ on it now');
  assert.equal(readableSeatCount({ ...member, seats: [seat('idle')], seats_total: 2 }), null);
});
test('trouble uses the p75 threshold and newest stage transition', () => {
  const member: WorkLaneMember = { spec_id: 'a', status: 'needs_qa', estimate_first: { p25: 1, median: 2, p75: 3 }, worked: { active_h: 3, elapsed_h: 3, censored: false, seats: 1, qa_rounds: 1, as_of: '' }, transitions: [{ status: 'needs_qa', at: '2026-11-08T12:00:00Z' }] };
  const now = Date.parse('2026-11-10T12:00:00Z');
  assert.deepEqual(readableTrouble(member, now), ['Needs QA 2d']);
  assert.deepEqual(readableTrouble({ ...member, worked: { ...member.worked!, active_h: 3.1, qa_rounds: 2 } }, now), ['1.1h over estimate', '2 review rounds', 'Needs QA 2d']);
  assert.deepEqual(readableTrouble({ spec_id: 'a' }, now), []);
});

test('missing classes fall back to legacy state and empty goals stay queued', () => {
  assert.equal(readableGoalClass({ ...goal, total: 0, working: true }, 'w'), 'queued');
  assert.equal(readableLaneClass(lane({ goals: [{ ...goal, goal_id: 'g', title: 'G', rank: 1 }] })), 'moving');
  assert.equal(readableLaneClass(lane({ goals: [{ ...goal, goal_id: 'g', title: 'G', rank: 1, state: 'not_started' }] })), 'idle');
});
test('trouble thresholds require all inputs and a full two days', () => {
  const now = Date.parse('2026-11-10T12:00:00Z');
  const member: WorkLaneMember = { spec_id: 's', status: 'in_progress', transitions: [{ status: 'in_progress', at: '2026-11-08T12:00:01Z' }], worked: { active_h: 9, elapsed_h: null, censored: false, seats: 0, qa_rounds: 1, as_of: '' } };
  assert.deepEqual(readableTrouble(member, now), []);
  assert.equal(readableSeatCount({ ...member, seats: [seat('working'), seat('working')], seats_total: 2 }), '2 on it now');
  assert.equal(readableHours(0), '<1h left');
  assert.equal(readableAge('2026-11-10T11:00:01Z', now), '59m');
});

test('display boundaries floor ages and round hours without inventing missing inputs', () => {
  const now = Date.parse('2026-11-10T12:00:00Z');
  for (const [offset, expected] of [[59_999, 'now'], [60_000, '1m'], [3_600_000, '1h'], [86_400_000, '1d']] as const)
    assert.equal(readableAge(new Date(now - offset).toISOString(), now), expected);
  for (const [hours, expected] of [[0.99, '<1h left'], [1, '~1h left'], [1.49, '~1h left'], [1.5, '~2h left']] as const)
    assert.equal(readableHours(hours), expected);
  assert.equal(readableHours(NaN), null);
});

test('a moving default goal uses the lane title and sorts last', () => {
  const item = lane({ goal_counts: [3, 0, 0, 0], goal_classes: 'mmw',
    goals: [{ ...goal, goal_id: 'later', title: 'Later', rank: 5 }, { ...goal, goal_id: 'earlier', title: 'Earlier', rank: 1 }],
    default_goal: { ...goal } });
  assert.deepEqual(readableLeadGoals(item).map(x => x.goal.title), ['Lane', 'Later']);
});

test('last activity is the card age stamp: state_at when paused, otherwise progress_at', () => {
  const l = lane({ state_at: '2026-11-14T10:00:00Z', progress_at: '2026-11-14T12:00:00Z' });
  assert.equal(readableLastActivity(l, 'paused'), '2026-11-14T10:00:00Z');
  for (const cls of ['idle', 'working', 'moving'] as const) assert.equal(readableLastActivity(l, cls), '2026-11-14T12:00:00Z');
});
test('activity order: most recent first, missing or bad stamps last, ties keep list order', () => {
  const rows = [['a', '2026-11-14T10:00:00Z'], ['b', null], ['c', '2026-11-14T12:00:00Z'], ['d', 'not a date'], ['e', '2026-11-14T10:00:00Z'], ['f', undefined]] as const;
  assert.deepEqual(readableByActivity([...rows], r => r[1]).map(r => r[0]), ['c', 'a', 'e', 'b', 'd', 'f']);
  assert.deepEqual(readableByActivity([], () => null), []);
});
test('map lanes: up to six busy lanes inside in list order, quiet lanes by last activity, parked left out', () => {
  const at = (h: number | null) => h === null ? null : new Date(Date.UTC(2026, 10, 14, 12) - h * 3600000).toISOString();
  const entry = (id: string, cls: LaneClass, h: number | null, question = false) => ({ id, cls, question, lane: lane({ lane_id: id, progress_at: at(h), state_at: at(h === null ? null : h + 100) }) });
  const lanes = [entry('m1', 'moving', 9), entry('p1', 'paused', 1), entry('w1', 'working', 5), entry('i1', 'idle', 50), entry('x', 'parked', 0), entry('p2', 'paused', null), entry('i2', 'idle', 2)];
  const map = readableMapLanes(lanes);
  assert.deepEqual(map.inner.map(l => l.id), ['m1', 'w1']);
  assert.deepEqual(map.extra, []);
  // p1 is stamped by state_at (101 h ago), so the idle lanes stamped by progress_at come first.
  assert.deepEqual(map.quiet.map(l => l.id), ['i2', 'i1', 'p1', 'p2']);
});
test('map lanes: more than six busy lanes choose questions, then working, then moving, each by last activity', () => {
  const at = (h: number) => new Date(Date.UTC(2026, 10, 14, 12) - h * 3600000).toISOString();
  const entry = (id: string, cls: LaneClass, h: number, question = false) => ({ id, cls, question, lane: lane({ lane_id: id, progress_at: at(h) }) });
  const lanes = [entry('m-old', 'moving', 30), entry('m-new', 'moving', 1), entry('w-old', 'working', 20), entry('q-moving', 'moving', 40, true),
    entry('w-new', 'working', 2), entry('m-mid', 'moving', 10), entry('q-working', 'working', 3, true), entry('m-tie-a', 'moving', 15), entry('m-tie-b', 'moving', 15)];
  const map = readableMapLanes(lanes);
  assert.deepEqual(map.inner.map(l => l.id), ['q-working', 'q-moving', 'w-new', 'w-old', 'm-new', 'm-mid']);
  assert.deepEqual(map.extra.map(l => l.id), ['m-tie-a', 'm-tie-b', 'm-old']);
  assert.deepEqual(map.quiet, []);
});

import * as readable from '../src/services/readableLanes';
const external = (state: 'working' | 'queued' | 'review', label = 'Dot') => ({ label, ref: `packet-${state}`, state, verified_at: '2026-11-10T10:00:00Z' });

test('lane activity overrides live seats and goal letters but preserves parked/paused precedence', () => {
  assert.equal(readableLaneClass(lane({ activity: 'working' })), 'working');
  assert.equal(readableLaneClass(lane({ activity: 'working', state: 'paused' })), 'paused');
  assert.equal(readableLaneClass(lane({ activity: 'working', parked: { at: null, reason: null } })), 'parked');
  for (const activity of ['waiting_on_dot', 'waiting_on_you', 'blocked', 'idle'] as const) {
    assert.equal(readableLaneClass(lane({ activity, goal_classes: 'm-' }), true), 'moving');
    assert.equal(readableLaneClass(lane({ activity, goal_classes: 'w-' })), 'idle');
    assert.equal(readableLaneClass(lane({ activity, goal_road: 'w', goal_counts: [1, 0, 0, 0] })), 'moving');
  }
  for (const activity of [null, undefined]) {
    assert.equal(readableLaneClass(lane({ activity }), true), 'working');
    assert.equal(readableLaneClass(lane({ activity, goal_classes: 'w-' })), 'working');
  }
});

test('lane words use the external label, keep paused words and suppress parked words', () => {
  for (const activity of ['working', 'waiting_on_dot', 'waiting_on_you', 'blocked', 'idle', null, undefined] as const) {
    for (const label of [undefined, 'Scout']) {
      const item = lane({ activity, ...(label ? { external: { label, working: 0, queued: 1, review: 0, verified_at: '2026-11-10T10:00:00Z' } } : {}) });
      const expected = activity === 'waiting_on_dot' ? `waiting on ${label ?? 'Dot'}` : activity === 'blocked' ? 'blocked' : null;
      assert.equal(readable.readableLaneWord(item), expected);
      assert.equal(readable.readableLaneWord({ ...item, state: 'paused' }), expected);
      assert.equal(readable.readableLaneWord({ ...item, parked: { at: null, reason: null } }), null);
    }
  }
});

test('external item work respects completed and open-question precedence and only working work counts as an agent', () => {
  const member: WorkLaneMember = { spec_id: 'a', status: 'backlog', seats: [], external: [external('working')] };
  assert.equal(readable.readableItemKind(member), 'working');
  assert.equal(readable.readableItemKind({ ...member, status: 'completed' }), 'done');
  assert.equal(readable.readableItemKind({ ...member, open_questions: { count: 1, first_question_id: 'q' } }), 'needs');
  for (const state of ['queued', 'review'] as const) {
    assert.equal(readable.readableItemKind({ ...member, external: [external(state)] }), 'later');
    assert.equal(readableSeatCount({ ...member, external: [external(state)] }), null);
  }
});

test('a working external entry is one more agent on it now, exactly like a working seat', () => {
  const seat = (activity: 'working' | 'idle') => ({ stream_id: `s-${activity}`, role: null, host: null, visibility: null, activity, last_activity: null });
  const member: WorkLaneMember = { spec_id: 'a', status: 'in_progress', seats: [], external: [external('working')] };
  assert.equal(readableSeatCount(member), '1 on it now');
  assert.equal(readableSeatCount({ ...member, seats: [seat('working')] }), '2 on it now');
  assert.equal(readableSeatCount({ ...member, seats: [seat('idle')] }), '1 on it now');
  assert.equal(readableSeatCount({ ...member, seats: [seat('working')], seats_total: 3 }), '2+ on it now');
  assert.equal(readableSeatCount({ ...member, external: [external('working'), external('working')] }), '2 on it now');
  assert.equal(readableSeatCount({ ...member, external: [] }), null);
  assert.equal(readableSeatCount({ spec_id: 'a' }), null);
  assert.equal('readableExternalLine' in readable, false);
});

test('queued-only sentence appears without moving backlog, while blocked/question/status prose wins otherwise', () => {
  const member: WorkLaneMember = { spec_id: 'a', status: 'backlog', status_line: 'Lead status.', external: [external('queued')] };
  assert.equal(readableSentence(member), 'Waiting for Dot');
  assert.equal(readable.readableItemKind(member), 'later');
  assert.equal(readableSentence({ ...member, status: 'blocked', blocked_line: 'approval' }), 'approval');
  assert.equal(readableSentence({ ...member, status: 'blocked' }), null);
  assert.equal(readableSentence({ ...member, open_questions: { count: 1, first_question_id: null } }), 'Waiting on your answer.');
  for (const state of ['working', 'review'] as const) assert.equal(readableSentence({ ...member, external: [...member.external!, external(state)] }), 'Lead status.');
  assert.equal(readableSentence({ ...member, external: [] }), 'Lead status.');
});

type StatusCase = { name: string; member: Omit<WorkLaneMember, 'spec_id'>; stage: string; kind: string; note: string | null };
const statusCases: StatusCase[] = JSON.parse(readFileSync(join(__dirname, 'fixtures/item-status-cases.json'), 'utf8'));

test('an item shows its own stage: started work is never Not started, and live work is an overlay', () => {
  for (const { name, member, stage, kind, note } of statusCases) {
    const item: WorkLaneMember = { spec_id: 'sample', ...member };
    assert.equal(readable.readableItemStage(item), stage, name);
    assert.equal(readable.readableItemKind(item), kind, name);
    assert.equal(readable.readableUnassigned(item), note, name);
  }
});

test('hours left belong to open items only, whatever estimate a finished or dropped one still carries', () => {
  for (const [median, text] of [[0, '<1h left'], [0.4, '<1h left'], [3, '~3h left'], [null, null], [undefined, null]] as const) {
    const estimate = median === undefined ? undefined : median === null ? null : { median };
    for (const worked of [null, { active_h: 4, elapsed_h: 5, censored: false, seats: 1, qa_rounds: 0, as_of: '' }]) {
      for (const status of ['backlog', 'analysis', 'ready_for_dev', 'in_progress', 'needs_qa', 'blocked'])
        for (const terminal of [null, 'completed', 'deprecated'] as const)
          assert.equal(readable.readableItemHours({ spec_id: 'a', status, terminal, estimate, worked }), terminal ? null : text, `${status} ${terminal} ${median}`);
      for (const status of ['completed', 'deprecated'])
        assert.equal(readable.readableItemHours({ spec_id: 'a', status, estimate, worked }), null, `${status} ${median}`);
    }
  }
});

type CheckCase = { name: string; member: Omit<WorkLaneMember, 'spec_id'>; shown: { bar: string | null; summary: string | null; warning: string | null; notice: string | null; groups: Array<[string, number | null, string[]]>; passed: string[]; recent: string[] } };
const checkCases: CheckCase[] = JSON.parse(readFileSync(join(__dirname, 'fixtures/item-check-cases.json'), 'utf8'));

test('checks: the bar stands only on results that agree with the list, a waiver is no pass, and a gap is said', () => {
  for (const { name, member, shown } of checkCases) {
    const checks = readable.readableChecks({ spec_id: 'sample', ...member })!;
    const { bar, summary, warning, notice, groups, passed } = checks;
    assert.deepEqual({ bar: bar && `${bar.done}/${bar.total}`, summary, warning, notice, groups: groups.map(g => [g.name, g.count, g.titles.map(title => `${g.mark}  ${title}`)]), passed,
      recent: (member.recent ?? []).map(entry => readable.readableCheckEvent(entry as { count?: number })) }, shown, name);
  }
  const loading = readable.readableChecks({ spec_id: 'a', ac_checked: 1, ac_total: 3 }, true)!;
  assert.deepEqual([loading.bar, loading.summary, loading.notice], [null, '3 checks', 'Loading checks']);
  for (const none of [{}, { ac_checked: null, ac_total: null }, { ac_checked: 0, ac_total: 0, criteria: [] }])
    assert.equal(readable.readableChecks({ spec_id: 'a', status: 'completed', ...none }), null);
});

type AcceptanceCase = { name: string; status: string; error: string | null; counts: (LaneViewChecks & { total: number }) | null; rows: Array<{ title: string; disposition: 'done' | 'waived' | 'tracked' | 'parked' | 'open' }>; complete: boolean };
const acceptance: { cases: AcceptanceCase[] } = JSON.parse(readFileSync(join(__dirname, 'fixtures/acceptance-cases.json'), 'utf8'));

test('checks: every reading the daemon can send is shown whole, with its own numbers', () => {
  for (const { name, status, error, counts, rows, complete } of acceptance.cases) {
    // As the daemon sends it: at most 40 rows, the unresolved ones first, in file order.
    const kept = new Set([...rows].sort((a, b) => Number(['done', 'waived'].includes(a.disposition)) - Number(['done', 'waived'].includes(b.disposition))).slice(0, 40));
    const criteria = rows.filter(row => kept.has(row));
    if (!counts) {
      const unread = readable.readableChecks({ spec_id: 'sample', status, criteria: [], acceptance_error: error, ac_checked: null, ac_total: null })!;
      assert.deepEqual([unread.bar, unread.groups, unread.summary], [null, [], null], name);
      assert.match(unread.notice!, /^Checks cannot be read: /, name);
      continue;
    }
    const listed = error !== 'missing';
    const item = { spec_id: 'sample', status, criteria, checks: { ...counts, listed: criteria.length },
      ac_checked: listed ? counts.passed + counts.waived : null, ac_total: listed ? counts.total : null };
    const checks = readable.readableChecks(item);
    if (!counts.total) { assert.equal(checks, null, name); continue; }
    const left = counts.open + counts.tracked + counts.parked;
    assert.deepEqual(checks!.bar, { done: counts.total - left, total: counts.total }, name);
    assert.equal(checks!.notice, rows.length > 40 ? `Showing 40 of ${rows.length} checks` : null, name);
    assert.match(checks!.summary!, new RegExp(`^${counts.passed} passed\\b.* ${counts.open} left$`), name);
    for (const { key, count, titles } of checks!.groups)
      assert.deepEqual([count, titles], [counts[key], rows.filter(row => row.disposition === key).map(row => row.title)], `${name}: ${key}`);
    assert.equal(checks!.groups.reduce((sum, group) => sum + group.count!, 0), counts.total - counts.passed, name);
    const finished = readable.readableChecks({ ...item, status: 'completed' })!;
    assert.equal(finished.warning, left ? `${left} ${left === 1 ? 'check' : 'checks'} unverified` : null, name);
    if (complete) assert.equal(finished.warning, null, name);
  }
});

test('activity: a waiver is never a pass, and an entry that cannot tell them apart claims neither', () => {
  for (const [entry, text] of [[{ count: 2, waived: 0 }, '2 checks passed'], [{ count: 1, waived: 1 }, '1 check passed · 1 check waived'],
    [{ count: 0, waived: 1 }, '1 check waived'], [{ count: 3 }, 'Checklist updated'], [{ count: 1 }, 'Checklist updated'], [{ count: 0, waived: 0 }, null]] as const)
    assert.equal(readable.readableCheckEvent(entry), text);
});

test('expected waits: x letters read as waiting, keep their road place and never read as blocked', async () => {
  const { readableDots, readableItemKind, readableItemOrder, readableItemStage, readableLaneWord, readableQueuedLine, readableRoad, readableStopWord } = await import('../src/services/readableLanes');
  const until = '2027-01-08T19:00:00Z';
  const day = new Date(until);
  const label = `${['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][day.getMonth()]} ${day.getDate()}`;
  const queued = { ...goal, state: 'not_started' as const, goal_id: 'a', title: 'A', rank: 1, pos: 0 };
  const waits = { ...goal, done: 0, total: 1, blocked: 1, waiting: 1, wait: { items: 1, next_check: until }, goal_id: 'b', title: 'B', rank: 0, pos: 1 };
  const item = lane({ goals: [queued, waits], goal_classes: 'qx-', goal_road: 'qx', goal_counts: [0, 0, 1, 0] });
  assert.equal(readableGoalClass(waits, 'x'), 'waiting');
  assert.equal(readableGoalClass({ ...waits, moving: 0, working: false }), 'waiting');
  const road = readableRoad(item);
  assert.deepEqual(road.map(stop => [stop.goal.goal_id, stop.goalClass, stop.number, stop.position]),
    [['a', 'queued', 1, 'next'], ['b', 'waiting', 2, null]]);
  assert.deepEqual(readableDots(item, road).dots, ['next', 'waiting']);
  assert.deepEqual(readableStopWord(road[1]!), { text: `waiting until ${label} · 0/1` });
  const mixed = { goal: { ...waits, total: 3, blocked: 2, waiting: 1 }, goalClass: 'blocked' as const, isDefault: false, number: 1, position: null };
  assert.deepEqual(readableStopWord(mixed), { text: '1 blocked · 1 waiting · 0/3', tone: 'yellow' });
  assert.equal(readableLaneWord(lane({ activity: 'blocked', waiting: { items: 1, next_check: until, activity: 'waiting' } })), `waiting until ${label}`);
  assert.equal(readableLaneWord(lane({ activity: 'blocked', waiting: { items: 1, next_check: until, activity: 'blocked' } })), 'blocked');
  // Mixed work keeps its ordinary activity; its only blocker is still a wait, so the word stays Waiting.
  assert.equal(readableLaneWord(lane({ activity: 'blocked', waiting: { items: 1, next_check: until, activity: 'idle' } })), `waiting until ${label}`);
  const wait = { state: 'waiting', until, reason: 'Thirty-day comparison.' };
  const member = { spec_id: 'w', status: 'blocked', blocked_line: 'Comparison runs to January.', next_line: 'Compare wake counts.', expected_wait: wait };
  assert.equal(readableItemKind(member), 'waiting');
  assert.equal(readableItemStage(member), 'Waiting');
  const attended = { ...member, lead_seat: {}, seats: [{ activity: 'idle' as const }] };
  assert.equal(readableItemKind(attended), 'waiting');
  assert.equal(readableItemStage(attended), 'Waiting');
  assert.equal(readableItemKind({ ...attended, open_questions: { count: 1 } }), 'needs');
  assert.equal(readableItemStage({ spec_id: 'b', status: 'blocked', blocked_line: 'Supplier outage.' }), 'Blocked');
  assert.equal(readableSentence(member), `Waiting until ${label}. Thirty-day comparison. Next check: Compare wake counts.`);
  assert.equal(readableQueuedLine(member), `Waiting until ${label}`);
  for (const state of ['due', 'ended', 'question', 'unverified']) {
    assert.equal(readableItemKind({ ...member, expected_wait: { ...wait, state } }), 'blocked', state);
    assert.equal(readableItemStage({ ...member, expected_wait: { ...wait, state } }), 'Blocked', state);
  }
  assert.deepEqual(readableItemOrder([member, { spec_id: 'b', status: 'blocked' }, { spec_id: 'l', status: 'backlog' },
    { spec_id: 'd', status: 'completed' }]).map(row => row.member.spec_id), ['b', 'l', 'w', 'd']);
});

test('only observation details fall back to the full check, and a compact check still wins', () => {
  const row = { spec_id: 'sample', status: 'waiting', next_line: null, next_action_text: 'Compare all results.' };
  assert.equal(readable.readableWaitDetails(row).next, row.next_action_text);
  assert.equal(readable.readableWaitDetails({ ...row, next_line: 'Compare.' }).next, 'Compare.');
  assert.equal(readable.readableWaitDetails({ ...row, status: 'blocked' }).next, null);
});

test('stored waits keep their review and never absorb another blocker', async () => {
  const { readableItemKind, readableItemStage, readableSentence, shownBlocked } = await import('../src/services/readableLanes');
  const wait = { state: 'waiting', until: '2027-01-08T13:30:00Z', reason: 'Compare samples.' };
  const member = { spec_id: 'sample', status: 'waiting', expected_wait: wait, next_line: 'Count rows.' };
  assert.equal(readableItemKind(member), 'waiting');
  assert.equal(readableItemStage(member), 'Waiting');
  assert.equal(readableSentence(member), 'Waiting · 2027-01-08T13:30:00Z · Compare samples. · Count rows.');
  assert.equal(readableItemStage({ ...member, expected_wait: undefined }), 'Unverified');
  for (const state of ['due', 'ended', 'unverified']) {
    const review = { ...member, expected_wait: { ...wait, state } };
    assert.equal(readableItemKind(review), 'needs');
    assert.equal(readableItemStage(review), state === 'unverified' ? 'Unverified' : 'Review due');
  }
  for (const version of [2, 3]) {
    const mixed = { ...goal, total: 2, done: 0, moving: 0, working: false, blocked: 1, waiting: 1, wait_projection_version: version };
    assert.equal(shownBlocked(mixed), 1);
    assert.equal(readableGoalClass(mixed), 'blocked');
  }
});
