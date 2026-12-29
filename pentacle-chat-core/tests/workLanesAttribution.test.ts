import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { normalizeWorkLanesInventory } from '../src';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/work-lanes-inventory.json', import.meta.url), 'utf8'));

function frameWith(member: Record<string, unknown>) {
  const lane = structuredClone(fixture.inventory_frame.lanes[1]);
  lane.members = [{ spec_id: 'spec_demo__span', title: 'Span', status: 'in_progress', ...member }];
  return { ...fixture.inventory_frame, lanes: [lane] };
}

test('member seats and open questions normalize additively', () => {
  const inventory = normalizeWorkLanesInventory(frameWith({
    seats: [
      { stream_id: 'host-a:lead', role: 'lead', host: 'host-a', visibility: 'hidden', parent_stream_id: 'host-a:fd',
        activity: 'working', last_activity: '2026-10-09T00:00:00Z' },
      { stream_id: 'host-a:qa', role: 'qa', activity: 'sleeping' },
      { role: 'worker' },
    ],
    seats_total: 9,
    open_questions: { count: 2, first_question_id: 'q-1' },
  }));
  const member = inventory!.lanes[0].progress!.members[0];
  assert.deepEqual(member.seats.map((s) => [s.stream_id, s.activity]), [['host-a:lead', 'working'], ['host-a:qa', 'unknown']]);
  assert.equal(member.seats_total, 9);
  assert.deepEqual(member.open_questions, { count: 2, first_question_id: 'q-1' });
});

test('an older daemon without attribution reads as an unknown number of seats and no questions', () => {
  const member = normalizeWorkLanesInventory(frameWith({}))!.lanes[0].progress!.members[0];
  assert.deepEqual(member.seats, []);
  assert.equal(member.seats_total, undefined);
  assert.equal(normalizeWorkLanesInventory(frameWith({ seats: [], seats_total: 0 }))!.lanes[0].progress!.members[0].seats_total, 0);
  assert.deepEqual(member.open_questions, { count: 0, first_question_id: null });
});

test('a lead_lost fault presents as active, not paused', () => {
  const lane = normalizeWorkLanesInventory(fixture.inventory_frame)!.lanes.find((l) => l.lane_id === 'wl-paused-0004')!;
  assert.equal(lane.state, 'active');
  assert.equal(lane.state_reason, 'lead_lost');
});

test('check results and a waiver in the activity normalize, and malformed ones stay absent', () => {
  const read = (extra: Record<string, unknown>) => normalizeWorkLanesInventory(frameWith(extra))!.lanes[0].progress!.members[0];
  const checks = { passed: 2, waived: 1, tracked: 0, parked: 0, open: 0 }, at = '2026-10-09T00:00:00Z', spec_id = 'spec_demo__span';
  assert.deepEqual(read({ checks }).checks, checks);
  for (const bad of [undefined, null, [], { ...checks, open: -1 }, { ...checks, open: undefined }]) assert.equal(read({ checks: bad }).checks, undefined);
  assert.equal(read({ criteria: [], acceptance_error: 'repeated' }).acceptance_error, 'repeated');
  for (const bad of [undefined, null, 1, '']) assert.equal(read({ acceptance_error: bad }).acceptance_error, undefined);
  assert.deepEqual(read({ recent: [{ at, spec_id, kind: 'checks', count: 0, waived: 1 }, { at, spec_id, kind: 'checks', count: 2 }, { at, spec_id, kind: 'checks', count: 0 }] }).recent,
    [{ at, spec_id, kind: 'checks', count: 0, waived: 1 }, { at, spec_id, kind: 'checks', count: 2 }]);
});
