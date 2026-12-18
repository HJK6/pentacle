'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { reviewSnapshot, retentionPlan } = require('../lib/design_retention.cjs');

const day = 86400000;
const now = Date.UTC(2026, 5, 1);
const iso = offset => new Date(now + offset * day).toISOString();
function review(revision_id, offset = 0, design_id = 'web', extra = {}) {
  return {
    state: 'open', created_at: iso(offset), answered_at: null, snoozed_until: null,
    envelope: { card: { kind: 'review', design: { project_id: 'example', design_id, revision_id } }, options: [{ value: 'accept' }] },
    ...extra,
  };
}
function plan(names, rows, { at = 0, starts = [], available = names, keep } = {}) {
  const order = names.map((id, i) => ({ id, start: starts[i] === undefined ? -Infinity : now + starts[i] * day }));
  const snapshot = reviewSnapshot(() => rows, now + at * day);
  assert.equal(snapshot.refused, undefined);
  return retentionPlan({ project: 'example', order, available: new Set(available.filter(Boolean)), snapshot, keep });
}
const approved = (state, time) => ({ state, answered_at: iso(time), answer: { selections: ['accept'] } });

test('U1/U2 distinct history and the review journey, including holds outside the cap', () => {
  assert.deepEqual(plan(['A', 'B', 'C', 'A', 'D'], []).history, ['D', 'A', 'C']);
  const order = ['P', 'Q', 'R1'], rows = [];
  const check = (history, iterations, originals, remove = []) => {
    assert.deepEqual(plan(order, rows), { history, iterations, originals, keep: [...history, ...originals, ...iterations], remove });
  };
  check(['R1', 'Q', 'P'], [], []);
  rows.push(review('R1', -2));
  check(['P'], ['R1'], ['Q']);
  const separate = plan([...order, 'S1', 'S2'], rows);
  assert.deepEqual(separate.keep, ['S2', 'S1', 'P', 'Q', 'R1']);
  assert.deepEqual(separate.remove, []);
  Object.assign(rows[0], { state: 'answered', answered_at: iso(-1.5), answer: { selections: [], custom_text: 'adjust' } });
  order.push('R2');
  check(['R2', 'P'], ['R1'], ['Q']);
  rows.push(review('R2', -1));
  check(['P'], ['R2', 'R1'], ['Q']);
  order.push('R3');
  check(['R3', 'P'], ['R2', 'R1'], ['Q']);
  order.push('R4');
  check(['R4', 'R3', 'P'], ['R2', 'R1'], ['Q']);
  order.push('R5');
  check(['R5', 'R4', 'R3'], ['R2', 'R1'], ['Q'], ['P']);
  order.shift();
  Object.assign(rows[1], approved('consumed', 0));
  check(['R5', 'R4', 'R3'], [], [], ['Q', 'R1', 'R2']);
});

test('U3 five iterations retain the newest three, selected included, plus original and full history', () => {
  const ids = ['A', 'B', 'C', 'D', 'E'];
  const result = plan(['X', 'P', 'Q', ...ids], ids.map((id, i) => review(id, i - 5)).reverse());
  assert.deepEqual(result.iterations, ['E', 'D', 'C']);
  assert.deepEqual(result.originals, ['Q']);
  assert.deepEqual(result.history, ['B', 'A', 'P']);
  assert.deepEqual(result.remove, ['X']);
});

test('U4 approval, feedback, dismissal, expiry, Later and rolling 30-day reconstruction', () => {
  const names = ['Q', 'R', 'S', 'T'];
  for (const state of ['answered', 'consumed']) {
    const row = review('R', -6, 'web', approved(state, -1));
    assert.deepEqual(plan(names, [row], { at: -2 }).originals, ['Q']);
    assert.deepEqual(plan(names, [row], { at: -1 }).iterations, []);
    assert.deepEqual(plan(names, [row, review('T')]).originals, ['S']);
  }
  const feedback = review('R', -6, 'web', { state: 'answered', answered_at: iso(-2), answer: { custom_text: 'change' } });
  const dismissed = review('R', -6, 'web', { state: 'dismissed', updated_at: iso(-2) });
  const expired = review('R', -6, 'web', { state: 'expired', updated_at: iso(0) });
  expired.envelope.expired_at = iso(-2);
  for (const row of [feedback, dismissed, expired]) {
    assert.deepEqual(plan(names, [row]).iterations, ['R']);
    assert.deepEqual(plan(names, [row], { at: 1 }).iterations, []);
    assert.deepEqual(plan(names, [row, review('T', 2)], { at: 2 }).originals, ['S']);
  }
  for (const snoozed_until of [null, iso(1)]) {
    assert.deepEqual(plan(names, [review('R', -30, 'web', { state: 'open', snoozed_until })]).iterations, ['R']);
  }
  assert.deepEqual(plan(names, [review('R', -31)]).iterations, []);
  const daily = Array.from({ length: 32 }, (_, i) => review(i ? 'T' : 'R', i - 31, 'web', { state: 'dismissed', updated_at: iso(i - 31) }));
  assert.deepEqual(plan(names, daily), plan(names, daily.slice(1)));
  assert.deepEqual(plan(names, daily).originals, ['S']);
});

test('U5 distinct iterations are ranked project-wide by last ask, with one original per run', () => {
  const rows = [review('A', -5), review('B', -4, 'mobile'), review('C', -3), review('D', -2), review('A', -1, 'mobile')];
  const other = review('P'); other.envelope.card.design.project_id = 'elsewhere';
  const result = plan(['P', 'Q', 'A', 'S', 'B', 'C', 'D'], [...rows, other]);
  assert.deepEqual(result.originals, ['Q', 'S']);
  assert.deepEqual(result.iterations, ['A', 'D', 'C']);
  assert.deepEqual(result.history, ['B', 'P']);
});

test('U6 resolve the selection at ask time across rollbacks, missing revisions and gaps', () => {
  const order = ['Q', 'R', 'S', 'R'], starts = [-50, -45, -4, -2];
  assert.deepEqual(plan(order, [review('R')], { starts }).originals, ['S']);
  assert.deepEqual(plan(order, [review('R', -3)], { starts }).originals, ['Q']);
  assert.deepEqual(plan(['Q', 'R'], [review('R')], { starts }).originals, ['Q']);
  for (const id of ['Q', 'missing']) assert.deepEqual(plan(order, [review(id)], { starts }).originals, []);
  assert.deepEqual(plan(['Q', null, 'R'], [review('R')]).originals, []);
  assert.deepEqual(plan(order, [review('R')], { starts, available: ['R', 'Q'] }).originals, []);
});

test('U7 count only non-held rows and exclude report reviews before checking design fields', () => {
  const page = Array(1999).fill({ created_at: iso(-10) });
  const read = rows => reviewSnapshot(() => rows, now);
  assert.deepEqual(read([...page, { state: 'held' }]).reviews, []);
  assert.deepEqual(read([...page, { created_at: iso(-35) }]).reviews, []);
  for (const age of [-10, -34]) assert.match(read([...page, { created_at: iso(age) }]).refused, /34 days/);
  const report = { created_at: iso(0), envelope: { card: { kind: 'review', subkind: 'report', report: {} } } };
  assert.deepEqual(read([report, { created_at: iso(0) }, { envelope: review().envelope }, { ...review(), state: 'held' }]).reviews, []);
  for (const key of ['design_id', 'revision_id', 'project_id']) {
    const row = review('R'); delete row.envelope.card.design[key];
    assert.match(read([row]).refused, /malformed/);
  }
});
